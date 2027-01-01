"""OCR engine: puts an invisible text layer over every recognized word of a PDF.

Steps for each page
1. Real (visible) text is covered in the page image; it stays unchanged and is not recognized once
more. An old, invisible OCR layer is removed before.
2. Stage 1: three Tesseract variants (400 dpi, 300 dpi, Sauvola binarization) vote on every word
(agreement, confidence, dictionary).
If the page lies sideways or upside down (suspicious result + Tesseract OSD), stage 1 is repeated rotated.
3. Stage 2: what has not been recognized with confidence is read in more variants (background
normalized, reduced, vertical text rotated, dark areas inverted, overlooked blocks of text
one by one, the crops bundled into a few Tesseract calls) and voted on again together with stage 1.
Speckled black-and-white pages (fax) are cleaned of specks before.
4. Dictionary correction (umlauts/ß, typical confusions, separated words), then insertion as
invisible text (GlyphLessFont like Tesseract/OCRmyPDF) with exact position and reading direction.
"""

import collections
import contextlib
import dataclasses
import difflib
import gc
import hashlib
import heapq
import html
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
import pikepdf
import pymupdf

import readers
import lexicon
import old_script
import word_order
from language import T, Tn, decimal

# program folder: next to the .exe (portable version) or next to this script
HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
_BUNDLED = HERE / "tesseract" / "tesseract.exe"       # bundled copy (portable version)
TESSERACT = _BUNDLED if _BUNDLED.exists() else Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
# language data: the bundled one (tessdata_best) next to the program, otherwise that of the Tesseract installation
_TESSDATA_CANDIDATES = [HERE / "tessdata", TESSERACT.parent / "tessdata"]
TESSDATA = next((d for d in _TESSDATA_CANDIDATES if (d / "deu.traineddata").is_file()), _TESSDATA_CANDIDATES[0])
LANG = "deu"                  # in tests, deu alone is more accurate than deu+eng (umlauts!) and recognizes English anyway
# fast mode: the same model with integer weights (combine_tessdata -c), if available
FAST_LANG = "deu_int" if (TESSDATA / "deu_int.traineddata").exists() else LANG
MAIN_DPI, ALT_DPI = 400, 300
# Fraktur (blackletter type of old prints): a language model of its own, the first available one is taken (the models of
# UB Mannheim read prints of the 18th/19th century much better than deu_latf from tessdata_best).
# PDF_OCR_FRAKTUR=model name chooses one, PDF_OCR_FRAKTUR=off turns off Fraktur recognition (comparisons).
FRAKTUR_MODELS = ("frak2021", "german_print", "deu_latf")
_FRAKTUR_CHOICE = os.environ.get("PDF_OCR_FRAKTUR", "")
FRAKTUR_LANG = (None if _FRAKTUR_CHOICE == "off" else _FRAKTUR_CHOICE or
                next((m for m in FRAKTUR_MODELS if (TESSDATA / f"{m}.traineddata").is_file()), None))
MAX_MPIXELS = 80              # upper limit per variant (very large pages are read a little smaller)
RENDER_MPIXELS = 120          # upper limit when rasterizing the page (A0 plans would otherwise take several GB)
CONFIDENT = 80                # from this confidence on, a word from stage 1 counts as certain (it is covered for stage 2)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class OcrError(Exception):
    pass


class OcrTimeout(OcrError):
    """Tesseract has exceeded the time limit of an additional run that is not essential."""


class OcrOutOfMemory(OcrError):
    """Tesseract has stopped for lack of memory (see _tesseract_error)."""


# --------------------------------------------------------------------------------------------
# Tesseract
# --------------------------------------------------------------------------------------------

@dataclass
class Word:
    text: str
    conf: float
    x0: float
    y0: float
    x1: float
    y1: float
    rot: int = 0              # reading direction as a PyMuPDF rotation angle (0, 90 = from bottom to top, 180, 270)
    var: int = 0              # variant
    line: tuple = ()          # (variant, line id)
    lbox: tuple = None        # box of the whole line of text (page coordinates) -> common baseline/size
    order: tuple = field(default=(0, 0))
    support: int = 1          # how many variants gave this reading


_TOKEN = re.compile(r"<span class='(ocr_line|ocr_header|ocr_caption|ocr_textfloat|ocrx_word)' "
                    r"id='[^']*' title=[\"']([^\"']*)[\"'][^>]*>([^<]*)")


def _props(title):
    out = {}
    for part in title.split(";"):
        k, _, v = part.strip().partition(" ")
        out[k] = v
    return out


def parse_hocr(text):
    """-> list of lines: (line_props, [(word, conf, x0, y0, x1, y1), ...])"""
    lines = []
    for kind, title, content in _TOKEN.findall(text):
        p = _props(title)
        if kind != "ocrx_word":
            lines.append((p, []))
            continue
        word = html.unescape(content).strip()
        if not word or not lines:
            continue
        x0, y0, x1, y1 = (int(v) for v in p["bbox"].split())
        lines[-1][1].append((word, float(p.get("x_wconf", 0)), x0, y0, x1, y1))
    return [l for l in lines if l[1]]


def tess_env(threads=1):
    env = os.environ.copy()
    env["TESSDATA_PREFIX"] = str(TESSDATA) if _TESS_CWD is None else TESSDATA.name
    env["OMP_THREAD_LIMIT"] = str(threads)
    return env


# Tesseract does not find its language data if the path contains characters that do not belong to the language of Windows (C:\Users\Uğur\…): then relative to this folder
_TESS_CWD = None if str(TESSDATA).isascii() else str(TESSDATA.parent)
_running = set()
_running_lock = threading.Lock()
_aborted = threading.Event()        # set by kill_running(): no Tesseract starts after that
STRICT = os.environ.get("PDF_OCR_STRICT") == "1"         # for tests: an unexpected error in one page ends the file instead of only costing this page


def _run(cmd, data, threads, timeout=None):
    """Starts Tesseract; running processes are remembered so that cancelling can end them.
    timeout (s): after that the process is ended (only for additional readings that are not essential)."""
    if _aborted.is_set():
        raise OcrError(T("Canceled"))
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=tess_env(threads), cwd=_TESS_CWD, creationflags=NO_WINDOW)
    with _running_lock:
        _running.add(p)
    if _aborted.is_set():           # cancelled between start and registration
        p.kill()
    try:
        try:
            out, err = p.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise OcrTimeout(T("time limit of {n} s exceeded", n=round(timeout)))
    finally:
        with _running_lock:
            _running.discard(p)
    return p.returncode, out, err


def kill_running():
    _aborted.set()
    with _running_lock:
        procs = list(_running)
    for p in procs:
        try:
            p.kill()
        except OSError:
            pass


def _png(img):
    ok, png = cv2.imencode(".png", img, [cv2.IMWRITE_PNG_COMPRESSION, 1])
    if not ok:
        raise OcrError(T("The page image could not be encoded."))
    return png.tobytes()


def _bmp(img):
    ok, bmp = cv2.imencode(".bmp", img)
    if not ok:
        raise OcrError(T("The page image could not be encoded."))
    return bmp


def _ascii_tempdir():
    """Folder for temporary files passed to Tesseract, which on Windows only opens ASCII paths reliably. If the temp folder is
    below a user name with umlauts, its short 8.3 name usually helps. None: no such folder
    (images then go through stdin one by one)."""
    tmp = tempfile.gettempdir()
    if tmp.isascii():
        return tmp
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(32768)
            if ctypes.windll.kernel32.GetShortPathNameW(tmp, buf, len(buf)) and buf.value.isascii():
                return buf.value
        except (OSError, AttributeError):
            pass
    return None


_TMP = _ascii_tempdir()
# short-lived temporary file: if possible, Windows does not even write it to the disk (O_SHORT_LIVED)
_TMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_SHORT_LIVED", 0)


@contextlib.contextmanager
def _image_source(img):
    """Image for a Tesseract call -> (input on the command line, data for stdin). An uncompressed temporary file (BMP)
    is passed: on Windows Tesseract reads stdin very slowly, and encoding and decoding PNG costs more than writing the
    file (measured per full page 6–19 % less time, with a byte-identical result). Without an ASCII temp folder as PNG
    through stdin."""
    if _TMP is None:
        yield "stdin", _png(img)
        return
    data = _bmp(img)
    with tempfile.TemporaryDirectory(prefix="pdf-ocr-", dir=_TMP, ignore_cleanup_errors=True) as tmp:
        name = os.path.join(tmp, "page.bmp")
        with os.fdopen(os.open(name, _TMP_FLAGS, 0o600), "wb") as fh:
            fh.write(data)
        del data
        yield name, None


# Lack of memory in Tesseract/Leptonica: C++ "std::bad_alloc" (MinGW build: "terminate called after throwing
# an instance of 'std::bad_alloc'"), Leptonica "pixdata_malloc fail", general messages; Windows ends the
# process with STATUS_NO_MEMORY (0xC0000017) if memory runs out
_OOM_TEXT = re.compile(r"bad_alloc|malloc.{0,40}fail|alloc(ation)? fail|out of memory|not enough memory|"
                       r"insufficient memory|cannot allocate", re.I)
_OOM_CODES = {0xC0000017, 0xC0000017 - 2 ** 32}


def _tesseract_error(code, err):
    """Error of a Tesseract call as an exception; lack of memory as OcrOutOfMemory, so that the page can be repeated with
    a lower resolution (instead of giving up the whole file)."""
    msg = err.decode("utf-8", "replace").strip()[-500:] or f"Tesseract: {code}"
    if code in _OOM_CODES or _OOM_TEXT.search(msg):
        return OcrOutOfMemory(T("Tesseract: not enough memory ({error})", error=msg))
    return OcrError(msg)


def run_tesseract(img, dpi, psm=3, config=(), threads=1, lang=LANG, timeout=None):
    with _image_source(img) as (src, data):
        code, out, err = _run([str(TESSERACT), src, "stdout", "-l", lang, "--psm", str(psm),
                               "--dpi", str(int(dpi)), *config, "hocr"], data, threads, timeout)
    if code != 0:
        raise _tesseract_error(code, err)
    return parse_hocr(out.decode("utf-8", "replace"))


_PAGE_NO = re.compile(r"<div class='ocr_page'[^>]*?ppageno (\d+)")


def run_tesseract_batch(imgs, dpi, psm=6, config=(), threads=1, lang=LANG, timeout=None):
    """Several images in *one* Tesseract call (list of images): starting the program and loading the language model
    only happen once, which saves a good half of the time with many small crops.
    The result is the same as with single calls. -> list (per image) as from run_tesseract."""
    if len(imgs) < 2 or _TMP is None:                 # list of images only with ASCII paths (Tesseract/Windows)
        return [run_tesseract(img, dpi, psm, config, threads, lang, timeout) for img in imgs]
    with tempfile.TemporaryDirectory(prefix="pdf-ocr-", dir=_TMP, ignore_cleanup_errors=True) as tmp:
        names = []
        for k, img in enumerate(imgs):
            name = os.path.join(tmp, f"{k}.bmp")
            with os.fdopen(os.open(name, _TMP_FLAGS, 0o600), "wb") as fh:
                fh.write(_bmp(img))
            names.append(name)
        listing = os.path.join(tmp, "list.txt")
        with open(listing, "w", encoding="ascii") as fh:
            fh.write("\n".join(names) + "\n")
        code, out, err = _run([str(TESSERACT), listing, "stdout", "-l", lang, "--psm", str(psm),
                               "--dpi", str(int(dpi)), *config, "hocr"], None, threads, timeout)
    if code != 0:
        raise _tesseract_error(code, err)
    text = out.decode("utf-8", "replace")
    starts = [(m.start(), int(m.group(1))) for m in _PAGE_NO.finditer(text)] + [(len(text), -1)]
    result = [[] for _ in imgs]
    for (a, k), (b, _) in zip(starts, starts[1:]):
        if 0 <= k < len(imgs):
            result[k] = parse_hocr(text[a:b])
    return result


def _line_direction(props, words):
    """Reading direction of the line in the image (PyMuPDF convention, degrees counterclockwise)."""
    angle = props.get("textangle")
    if angle:
        return int(angle) % 360
    x0, y0, x1, y1 = (int(v) for v in props["bbox"].split())
    # A tall, narrow line = vertical text, but not for single narrow characters ("1", "l", "I")
    if (y1 - y0) > 1.5 * (x1 - x0) and sum(len(w[0]) for w in words) >= 3:
        if len(words) > 1:
            return 270 if words[1][3] > words[0][3] else 90
        return 270
    return 0


def _to_page(pts, img_rot, w_img, h_img):
    """Pixels of an image (rotated by img_rot counterclockwise) -> points in the original image."""
    if img_rot == 90:
        return [(h_img - v, u) for u, v in pts]
    if img_rot == 270:
        return [(v, w_img - u) for u, v in pts]
    if img_rot == 180:
        return [(w_img - u, h_img - v) for u, v in pts]
    return pts


_PARA_LIKE = re.compile(r"[(\[]?[8&]{1,2}[.,;:)\]]?")


def _fix_paragraph_sign(t, props, x0, y0, x1, y1):
    """Tesseract often reads "§" as "8" or "&". But a "§" reaches clearly below the baseline
    (measured ~20 % of the word size), an "8" or "&" does not (< 4 %)."""
    try:
        slope, off = (float(v) for v in props["baseline"].split())
        lx0, ly0, lx1, ly1 = (int(v) for v in props["bbox"].split())
    except (KeyError, ValueError):
        return t
    base = ly1 + off + slope * ((x0 + x1) / 2 - lx0)
    if (y1 - base) / max(y1 - y0, 1) > 0.12:
        return t.replace("8", "§").replace("&", "§")
    return t


def _ocr_words_by(deadline, limit, *args):
    """ocr_words with a time limit limit (s, None: none) that also ends at the time deadline at the latest; the time
    left is only measured at the start, so waiting in the queue counts too."""
    if deadline is not None:
        left = deadline - time.monotonic()
        if left < 1:
            raise OcrTimeout(T("time limit exceeded"))
        limit = left if limit is None else min(limit, left)
    return ocr_words(*args, timeout=limit)


def ocr_words_until(deadline, img, scale, img_rot, var, psm=3, config=(), threads=1, offset=(0, 0)):
    """ocr_words as an additional reading: time limit STAGE2_TIMEOUT, but at most until the deadline of the page."""
    left = min(STAGE2_TIMEOUT, deadline - time.monotonic())
    if left < 1:
        return []
    return ocr_words(img, scale, img_rot, var, psm, config, threads, offset, LANG, left)


def ocr_words(img, scale, img_rot, var, psm=3, config=(), threads=1, offset=(0, 0), lang=LANG, timeout=None):
    """Tesseract on img; returns words in page coordinates (pt).
    scale = pixels per pt of the *unrotated* image, offset = position of a crop (pixels)."""
    return _page_words(run_tesseract(img, 72 * scale, psm, config, threads, lang, timeout), img.shape, scale,
                       img_rot, var, offset)


def read_batch(imgs, dpi, psm=6, threads=1, timeout=None, deadline=None):
    """Batch call (run_tesseract_batch) with a fallback: if it exceeds the time limit, it is read again in groups of
    CROP_SPREAD images in parallel, a group is halved and read again, so that only the one difficult crop is
    lost and not all of them. So that the partial calls do not take arbitrarily long together, the whole process has a
    deadline (STAGE2_DEADLINE from the first call on, at most until the given deadline of the page); what has not been
    read by then stays unread.
    -> for each image the lines as from run_tesseract, or None if the image could not be read."""
    if timeout is not None:
        own = time.monotonic() + STAGE2_DEADLINE
        deadline = own if deadline is None else min(deadline, own)
    if deadline is not None:
        left = deadline - time.monotonic()
        if left < 1:
            return [None] * len(imgs)
        timeout = min(timeout, left) if timeout is not None else left
    try:
        return run_tesseract_batch(imgs, dpi, psm, (), threads, LANG, timeout)
    except OcrTimeout:
        if len(imgs) == 1:
            return [None]
        if len(imgs) > CROP_SPREAD:
            # groups in parallel: as with one call per group, at most the group with the difficult crop is lost,
            # not half of the batch
            parts = [imgs[k:k + CROP_SPREAD] for k in range(0, len(imgs), CROP_SPREAD)]
            with ThreadPoolExecutor(min(len(parts), 4)) as ex:
                done = list(ex.map(lambda part: read_batch(part, dpi, psm, threads, timeout, deadline), parts))
            return [lines for part in done for lines in part]
        half = len(imgs) // 2
        return (read_batch(imgs[:half], dpi, psm, threads, timeout, deadline)
                + read_batch(imgs[half:], dpi, psm, threads, timeout, deadline))


CROP_BORDER = 20              # pixels of white border around crops: Tesseract reads tightly cropped characters
                              # with little confidence (a single "2": 44 instead of 71)


def ocr_words_batch(items, scale, psm=6, threads=1, timeout=None, deadline=None):
    """Several crops of the same resolution in one Tesseract call.
    items: [(image, rotation, variant, offset)] -> words in page coordinates."""
    b = CROP_BORDER
    imgs = [cv2.copyMakeBorder(it[0], b, b, b, b, cv2.BORDER_CONSTANT, value=255) for it in items]
    words = []
    for img, (_, rot, var, off), lines in zip(imgs, items,
                                             read_batch(imgs, 72 * scale, psm, threads, timeout, deadline)):
        if lines is not None:
            words.extend(_page_words(lines, img.shape, scale, rot, var, (off[0] - b, off[1] - b)))
    return words


def _page_words(lines, shape, scale, img_rot, var, offset):
    h_img, w_img = shape[:2]
    words = []
    for li, (props, ws) in enumerate(lines):
        rot_img = _line_direction(props, ws)
        rot = (rot_img - img_rot) % 360
        lbox = None
        if "bbox" in props:
            lx0, ly0, lx1, ly1 = (int(v) for v in props["bbox"].split())
            lp = _to_page([(lx0, ly0), (lx1, ly1)], img_rot, w_img, h_img)
            lbox = ((min(p[0] for p in lp) + offset[0]) / scale, (min(p[1] for p in lp) + offset[1]) / scale,
                    (max(p[0] for p in lp) + offset[0]) / scale, (max(p[1] for p in lp) + offset[1]) / scale)
        for wi, (t, c, x0, y0, x1, y1) in enumerate(ws):
            if rot_img == 0 and _PARA_LIKE.fullmatch(t) and "baseline" in props:
                t = _fix_paragraph_sign(t, props, x0, y0, x1, y1)
            pts = _to_page([(x0, y0), (x1, y1)], img_rot, w_img, h_img)
            xs, ys = [p[0] + offset[0] for p in pts], [p[1] + offset[1] for p in pts]
            words.append(Word(t, c, min(xs) / scale, min(ys) / scale, max(xs) / scale, max(ys) / scale,
                              rot, var, (var, offset, li), lbox, (li, wi)))
    return words


# --------------------------------------------------------------------------------------------
# Image preparation
# --------------------------------------------------------------------------------------------

def resize_to(img, factor):
    if abs(factor - 1) < 1e-3:
        return img
    interp = cv2.INTER_CUBIC if factor > 1 else cv2.INTER_AREA
    return cv2.resize(img, None, fx=factor, fy=factor, interpolation=interp)


def normalize_background(gray):
    """Divides by the estimated background -> coloured areas become white, weak contrast is increased.
    The (smooth) background is estimated on a reduced image: the same result, much faster."""
    k = max(15, (min(gray.shape) // 40) | 1)
    f = min(1.0, 8 / k)                                # structuring element in the small image ~8 pixels
    small = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA) if f < 1 else gray
    ks = max(3, int(k * f) | 1)
    bg = cv2.morphologyEx(small, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ks, ks)))
    bg = cv2.GaussianBlur(bg, (0, 0), ks / 3)
    if f < 1:
        bg = cv2.resize(bg, (gray.shape[1], gray.shape[0]), interpolation=cv2.INTER_LINEAR)
    norm = cv2.divide(gray, np.maximum(bg, 1), scale=255)
    return cv2.normalize(norm, None, 0, 255, cv2.NORM_MINMAX)


def whiten(img, rects, scale, pad=1.0):
    h, w = img.shape[:2]
    for r in rects:
        x0, y0 = max(0, int((r[0] - pad) * scale)), max(0, int((r[1] - pad) * scale))
        x1, y1 = min(w, int((r[2] + pad) * scale) + 1), min(h, int((r[3] + pad) * scale) + 1)
        if x1 > x0 and y1 > y0:
            img[y0:y1, x0:x1] = 255


def dark_regions(gray, scale):
    """Finds dark areas (boxes with light text, for example). -> list (x0, y0, x1, y1) in pixels."""
    f = min(1.0, 25 / scale)                     # about 25 pixels per pt -> ~1/4 of the resolution
    small = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    k = max(5, int(3 * scale * f) | 1)           # ~3 pt window: text gets "smeared", areas stay
    blur = cv2.blur(small, (k, k))
    dark = (blur < 110).astype(np.uint8)
    dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(dark)
    out = []
    for x, y, w, h, area in stats[1:]:
        if w < 4 * k or h < 2 * k:               # too small for text
            continue
        pad = k
        out.append((max(0, int((x - pad) / f)), max(0, int((y - pad) / f)),
                    min(gray.shape[1], int((x + w + pad) / f)), min(gray.shape[0], int((y + h + pad) / f))))
    return out


def merge_boxes(boxes, gx, gy):
    """Merges rectangles (x0, y0, x1, y1) that touch each other with a distance of gx/gy."""
    boxes = [list(b) for b in boxes]
    changed = True
    while changed:
        changed = False
        boxes.sort()
        out = []
        for b in boxes:
            for o in out:
                if b[0] <= o[2] + gx and o[0] <= b[2] + gx and b[1] <= o[3] + gy and o[1] <= b[3] + gy:
                    o[0], o[1], o[2], o[3] = min(o[0], b[0]), min(o[1], b[1]), max(o[2], b[2]), max(o[3], b[3])
                    changed = True
                    break
            else:
                out.append(b)
        boxes = out
    return [tuple(b) for b in boxes]


def ink_map(gray, scale):
    """Ink in working resolution (~3 pixels per pt, ~216 dpi): >= 40 grey levels darker than the background.
    -> (mask 0/1, reduction)"""
    f = min(1.0, 3 / scale)
    small = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    small = cv2.medianBlur(small, 3)
    return (normalize_background(small) < 215).astype(np.uint8), f


def ink_regions(gray, scale, max_regions=150, ink_image=None):
    """Regions with "ink" that has not been recognized yet (lines/blocks of text), in pixels.
    Tesseract's page analysis sometimes overlooks whole blocks (pale small print, for example); read
    one by one, they are mostly recognized without problems. ink_image: ink_map(gray, scale) if already calculated."""
    raw, f = ink_image or ink_map(gray, scale)
    px = scale * f                                # pixels per pt in the map
    ink = cv2.dilate(raw, cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, int(1.5 * px)), max(1, int(0.8 * px)))))
    n, _, stats, _ = cv2.connectedComponentsWithStats(ink)
    boxes, dashes = [], []
    for x, y, w, h, area in stats[1:]:
        if h < 3 * px and 2 * px <= w <= 16 * px and w >= 2 * h:   # (minus in large type: over 10 pt wide)
            dashes.append((x, y, x + w, y + h))    # flat: minus/hyphen (not a block of its own)
            continue
        if h < 3 * px or w < 2 * px or h > 300 * px:   # noise or a huge area
            continue
        if area < 0.15 * w * h:                    # only thin lines/frames
            continue
        boxes.append((x, y, x + w, y + h))
    boxes = merge_boxes(boxes, 3 * px, 2.5 * px)   # words -> lines -> paragraphs
    boxes = [b for b in boxes if (b[3] - b[1]) >= 4 * px and (b[2] - b[0]) >= 2 * px]   # single "1" too
    # A minus sign directly to the left of a block belongs to it ("-2" in a matrix); otherwise the crop would
    # cut off the sign
    for dx0, dy0, dx1, dy1 in dashes:
        cy = (dy0 + dy1) / 2
        for k, (x0, y0, x1, y1) in enumerate(boxes):
            if -2 * px <= x0 - dx1 <= 2 * px and dx0 < x0 and y0 < cy < y1:    # (may overlap a little)
                boxes[k] = (min(x0, dx0), y0, x1, y1)
                break
    # Photos and filled areas (more than half "ink") are not blocks of text; otherwise large images on
    # slides push the small tables and labels out of the selection
    boxes = [b for b in boxes if raw[b[1]:b[3], b[0]:b[2]].mean() <= 0.5]
    boxes.sort(key=lambda b: -(b[2] - b[0]) * (b[3] - b[1]))
    pad = 2 * px
    return [(max(0, int((x0 - pad) / f)), max(0, int((y0 - pad) / f)),
             min(gray.shape[1], int((x1 + pad) / f)), min(gray.shape[0], int((y1 + pad) / f)))
            for x0, y0, x1, y1 in boxes[:max_regions]]


def vertical_regions(gray, scale, max_regions=30, ink_image=None):
    """Possible vertical text (axis labels, marginal notes), in pixels: letters on top of each other instead of
    side by side make tall, narrow blocks. Only these crops are read rotated, instead of the whole page in
    two rotations. ink_image: as in ink_regions."""
    ink, f = ink_image or ink_map(gray, scale)
    px = scale * f
    # Connect letters and words of a vertical line (gaps along the line up to ~4 pt, also across
    # a point/comma in numbers), neighbouring columns hardly
    ink = cv2.dilate(ink, cv2.getStructuringElement(cv2.MORPH_RECT, (max(1, int(0.6 * px)), max(3, int(4.5 * px)))))
    n, _, stats, _ = cv2.connectedComponentsWithStats(ink)
    boxes = []
    for x, y, w, h, area in stats[1:]:
        if h >= 10 * px and h >= 2.5 * w and 2 * px <= w <= 40 * px and area >= 0.15 * w * h:
            boxes.append((x, y, x + w, y + h))
    boxes = merge_boxes(boxes, 2 * px, 3 * px)
    boxes = [b for b in boxes if (b[3] - b[1]) >= 1.5 * (b[2] - b[0])]
    boxes.sort(key=lambda b: -(b[3] - b[1]))
    pad = 2 * px
    return [(max(0, int((x0 - pad) / f)), max(0, int((y0 - pad) / f)),
             min(gray.shape[1], int((x1 + pad) / f)), min(gray.shape[0], int((y1 + pad) / f)))
            for x0, y0, x1, y1 in boxes[:max_regions]]


def _frame_pixels(ink, scale, min_side_pt=7, big_side_pt=15):
    """Pixels of frames/boxes: shapes whose pixels are almost only on the outline and that have at least three straight
    sides (large angles from 15 pt on: two). Only the outline is returned; text that touches a frame from the
    inside is kept."""
    n, lab, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    min_side, big_side = min_side_pt * scale, big_side_pt * scale
    band = max(2, int(0.8 * scale))
    out = np.zeros_like(ink)
    for i in np.nonzero((stats[1:, 2] >= min_side) & (stats[1:, 3] >= min_side))[0] + 1:
        x, y, w, h, area = stats[i]
        sub = lab[y:y + h, x:x + w] == i
        inner = sub[band:-band, band:-band].sum() if w > 2 * band and h > 2 * band else 0
        if inner > 0.15 * area:
            continue                                   # too much "content" -> rather a character or a graphic
        sides = [sub[:band].any(0).mean(), sub[-band:].any(0).mean(),
                 sub[:, :band].any(1).mean(), sub[:, -band:].any(1).mean()]
        n_sides = sum(c >= 0.7 for c in sides)
        if n_sides >= 3 or (n_sides == 2 and w >= big_side and h >= big_side):
            edge = np.zeros_like(sub)
            edge[:band], edge[-band:], edge[:, :band], edge[:, -band:] = True, True, True, True
            out[y:y + h, x:x + w] |= (sub & edge).astype(np.uint8)
    return out


def remove_lines(gray, scale):
    """Removes lines of tables and forms, frames and boxes (such as checkboxes) from the image.
    Otherwise Tesseract reads lines as "I", "|" etc. and skips text between boxes.
    1. frames and boxes (only their outline)
    2. long lines (>= 30 pt) by morphological opening; no stroke of a letter is that long
    3. remaining thin strokes (>= 10 pt long, <= 1.5 pt thick), such as sides of boxes"""
    norm = normalize_background(gray)
    light = (norm < 230).astype(np.uint8)              # light grey boxes too (only for frames)
    ink = (norm < 180).astype(np.uint8)                # clear lines (otherwise, in blurred scans,
    if not light.any():                                # the edges of letters merge into "lines")
        return gray
    remove = _frame_pixels(light, scale)
    L = max(15, int(30 * scale))
    T = max(3, int(2.5 * scale))
    opened = None

    def outside_filled(mask):
        """Filled areas (thicker than 2.5 pt, such as dark boxes with light text) and their surroundings stay
        untouched; otherwise gaps between light letters would count as lines. Only the surroundings of what is to be removed
        are calculated: dilating with the large circle is the most expensive step, and pages of text do not need it."""
        nonlocal opened
        points = cv2.findNonZero(mask)
        if points is None:
            return mask
        if opened is None:
            opened = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (T, T)))
        x, y, w, h = cv2.boundingRect(points)
        r = 2 * T
        x0, y0 = max(0, x - r), max(0, y - r)
        near = opened[y0:min(mask.shape[0], y + h + r), x0:min(mask.shape[1], x + w + r)]
        if near.any():
            mask[y:y + h, x:x + w] &= 1 - cv2.dilate(near, _ellipse(2 * r + 1))[y - y0:y - y0 + h, x - x0:x - x0 + w]
        return mask
    for k in ((L, 1), (1, L)):
        remove |= cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, k))
    remove = outside_filled(remove)
    grown = cv2.dilate(remove, np.ones((3, 3), np.uint8))
    rest = ink & (1 - grown)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(rest, connectivity=8)
    thin, long_ = 1.5 * scale, 10 * scale
    w, h = stats[1:, 2], stats[1:, 3]
    bars = np.nonzero(((w <= thin) & (h >= long_)) | ((h <= thin) & (w >= long_)))[0] + 1
    # A vertical stroke with letters close to it is an "l", "I" or "1" in larger type (from ~14 pt on as long
    # as the edge of a box), not the rest of a line. Edges of boxes keep a distance from the content.
    # A vertical stroke on its own ("I", "l", "|" in formulas, tables, labels) also stays, unless it
    # touches a line that has already been removed (then it is the edge of a box) or lines up with other
    # pieces of lines in a column (interrupted/dashed axis).
    seg_v = max(3, int(3 * scale)) | 1
    vline = cv2.morphologyEx(remove | np.isin(lab, bars).astype(np.uint8), cv2.MORPH_OPEN,
                             cv2.getStructuringElement(cv2.MORPH_RECT, (1, seg_v)))
    keep = []
    for i in bars:
        x, y, bw, bh = stats[i, :4]
        if bh > bw:
            m = max(2, int(0.35 * bh))
            ys = slice(y + bh // 5, y + bh - bh // 5)
            side = np.concatenate([lab[ys, max(0, x - m):x].ravel(), lab[ys, x + bw:x + bw + m].ravel()])
            if np.any((side > 0) & (side != i)):
                continue
            r = max(3, int(0.8 * scale))
            x0, x1 = max(0, x - r), x + bw + r
            ends = np.concatenate([remove[max(0, y - r):y + r, x0:x1].ravel(),
                                   remove[max(0, y + bh - r):y + bh + r, x0:x1].ravel()])
            gap = int(1.5 * bh)
            ca = max(0, x - 2), x + bw + 2
            inline = np.concatenate([vline[max(0, y - gap):max(0, y - 2), ca[0]:ca[1]].ravel(),
                                     vline[y + bh + 2:y + bh + gap, ca[0]:ca[1]].ravel()])
            if not ends.any() and not inline.any():
                continue
        keep.append(i)
    bars = np.array(keep, dtype=int)
    if len(bars):
        remove |= np.isin(lab, bars).astype(np.uint8)
    rest = light & (1 - grown)
    remove |= _frame_pixels(rest, scale)               # boxes that only stand free without the lines
    remove = outside_filled(remove)
    if not remove.any():
        return gray
    # Where letters touch or cross a line (descender of the "g" on the line of a table, for example),
    # the line stays; pixels that belong to text are never deleted.
    text = light & (1 - remove)
    d = max(2, int(0.7 * scale))
    seg = max(3, int(3 * scale))
    vert = cv2.morphologyEx(remove, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, seg)))
    t = max(1, int(0.3 * scale))                                                             # real contact
    near_v = cv2.dilate(text, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 2 * t + 1)))     # text above/below
    left = cv2.dilate(text, np.ones((1, d + 1), np.uint8), anchor=(d, 0))                   # text on the left …
    right = cv2.dilate(text, np.ones((1, d + 1), np.uint8), anchor=(0, 0))                  # … and on the right
    crossing = left & right
    # horizontal line: leave it where text touches it; vertical ones only where text crosses them
    protect = np.where(vert > 0, crossing, near_v).astype(np.uint8)
    remove &= 1 - protect
    remove = cv2.dilate(remove, np.ones((3, 3), np.uint8)) & (1 - text)
    out = gray.copy()
    out[remove > 0] = 255
    return out


def _ellipse(k):
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))


def _open_ellipse(mask, k):
    """Like cv2.morphologyEx(mask, cv2.MORPH_OPEN, _ellipse(k)) for masks 0/1, only mostly much faster: a circle
    only fits where the square inside it fits too, and a rectangular erosion checks that in constant time per
    pixel. If it fits nowhere (thin type, lines), the result is empty; otherwise only the bounding rectangle
    of the spots found (plus the radius of the circle) is calculated."""
    circle, r = _ellipse(k), k // 2
    a = next(a for a in range(r, -1, -1) if circle[r - a:r + a + 1, r - a:r + a + 1].all())
    points = cv2.findNonZero(cv2.erode(mask, np.ones((2 * a + 1, 2 * a + 1), np.uint8)))
    out = np.zeros_like(mask)
    if points is None:
        return out
    x, y, w, h = cv2.boundingRect(points)
    x0, y0 = max(0, x - r), max(0, y - r)
    x1, y1 = min(mask.shape[1], x + w + r), min(mask.shape[0], y + h + r)
    eroded = cv2.erode(mask[y0:y1, x0:x1], circle)
    centers = np.zeros_like(eroded)                    # the erosion is only correct here (whole circle inside the crop)
    centers[y - y0:y - y0 + h, x - x0:x - x0 + w] = eroded[y - y0:y - y0 + h, x - x0:x - x0 + w]
    out[y0:y1, x0:x1] = cv2.dilate(centers, circle)
    return out


BACKGROUND_GAP = 8              # pt: gaps in coloured paper this narrow belong to the paper (to_gray)
TINTED_SHARE = 0.25       # from this share of coloured area on the page: coloured paper/background


def to_gray(rgb, scale):
    """Greyscale in which coloured text on a white background stays dark (a light green logo, for example):
    on an (almost) white background the darkest colour channel counts, otherwise the normal brightness,
    so that areas with a coloured background (highlighter, for example) do not become dark."""
    lum = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    mn = np.minimum(np.minimum(rgb[..., 0], rgb[..., 1]), rgb[..., 2])    # (faster than rgb.min(axis=2))
    colorful = (cv2.subtract(lum, mn) > 40).astype(np.uint8)
    if not colorful.any():
        return lum                                     # no strong colours on the page
    k = max(5, int(6 * scale) | 1)                     # larger than any stroke of text
    # Light background: above 200 after morphological closing of mn, which is the same as: not in a dark area
    # into which this circle fits completely
    bright = _open_ellipse((mn <= 200).astype(np.uint8), k) == 0
    # Only thin coloured structures (text, strokes up to ~4 pt) become dark; areas filled with colour
    # (circles, bars, legend fields) keep their brightness, otherwise they turn into "letters".
    d = max(3, int(4 * scale) | 1)
    thick = cv2.dilate(_open_ellipse(colorful, d), np.ones((3, 3), np.uint8))
    if BACKGROUND_GAP and np.count_nonzero(thick[::4, ::4]) >= TINTED_SHARE * thick[::4, ::4].size:
        # Coloured paper (or background): its narrow gaps between words and inside letters are not coloured
        # text. If they are made dark, Tesseract reads them as strokes ("let-me-first" on yellow paper).
        D = max(5, int(BACKGROUND_GAP * scale) | 1)
        thick = cv2.morphologyEx(thick, cv2.MORPH_CLOSE, np.ones((D, D), np.uint8))
    return np.where(bright & (thick == 0), mn, lum).astype(np.uint8)


def despeckle(gray, scale):
    """Removes specks (fax, dirty scans): tiny single dots that Tesseract otherwise reads as a point, comma, quotation
    mark or umlaut. Only works on clearly speckled pages; dots of an i, punctuation marks and strokes are
    larger and are kept. Only for black-and-white pages; in greyscale images single dark pixels are often
    part of fine type."""
    sample = gray[::3, ::3]
    if np.count_nonzero((sample > 40) & (sample < 215)) > 0.03 * sample.size:
        return gray
    ink = (gray < 128).astype(np.uint8)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    if n < 2:
        return gray
    tiny = np.flatnonzero(stats[1:, 4] <= max(1, round(0.25 * scale * scale))) + 1   # < 0.25 pt²
    if len(tiny) < 300 or len(tiny) < 0.2 * (n - 1):
        return gray
    spots = np.isin(lab, tiny)
    out = gray.copy()
    out[spots] = cv2.medianBlur(gray, 5)[spots]
    return out


def _light_background(gray):
    """Does binarization on this page separate white from a light area instead of text from the paper? On a white
    slide with a beige scan the Otsu threshold (this is how Tesseract binarizes) is at 226 and the "dark" class averages
    198 (text: below 150): the image turns black, Tesseract does not find a single word in it, and because all readings
    then agree, no further one is added."""
    t, dark = cv2.threshold(gray, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    return cv2.countNonZero(dark) > 0 and cv2.mean(gray, dark)[0] >= LIGHT_BACKGROUND


def _only_noise(norm):
    """Does the image with its background removed consist only of image noise? (see NOISE_THRESHOLD)"""
    threshold, ink = cv2.threshold(norm, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    return threshold >= NOISE_THRESHOLD and cv2.countNonZero(ink) >= NOISE_INK * ink.size


def has_ink(gray):
    """Is there anything left to read on the (covered) image at all? Measured by the paper tone of the page, so that
    even very pale text (lighter than grey value 215) does not count as an empty page."""
    sample = cv2.medianBlur(gray, 3)[::2, ::2].astype(np.int16)   # single noise pixels do not count
    paper = int(np.median(sample))
    # dark or light deviation from the background: white text on a dark slide is text too
    return np.count_nonzero(np.abs(sample - paper) >= 25) > 0.0001 * sample.size


# --------------------------------------------------------------------------------------------
# Voting
# --------------------------------------------------------------------------------------------

def _same_spot(a, b):
    ox = min(a.x1, b.x1) - max(a.x0, b.x0)
    oy = min(a.y1, b.y1) - max(a.y0, b.y0)
    if ox <= 0 or oy <= 0:
        return False
    if a.rot in (90, 270) or b.rot in (90, 270):   # vertical: swap the roles of x and y
        return ox >= 0.5 * min(a.x1 - a.x0, b.x1 - b.x0) and oy >= 0.3 * min(a.y1 - a.y0, b.y1 - b.y0)
    return oy >= 0.5 * min(a.y1 - a.y0, b.y1 - b.y0) and ox >= 0.3 * min(a.x1 - a.x0, b.x1 - b.x0)


def _drop_multiline(words):
    """Discards uncertain readings that reach across several lines of text: if one variant reads a matrix with two lines
    "1 1 1 / 1 1 1" as one word ("ROLLEN", confidence 33) while other variants see certain single words in two
    different lines there, that is not a word; otherwise, being the only reading that covers the whole spot,
    it would outvote the correct single words."""
    sure = [w for w in words if w.conf >= 90 and w.rot == 0 and lexicon.is_valid(w.text)]
    if not sure:
        return words
    band = collections.defaultdict(list)
    for s in sure:
        band[int((s.y0 + s.y1) / 2 // 10)].append(s)
    out = []
    for w in words:
        if w.conf < 70 and w.rot == 0:
            # covered certain words of other variants, not the same reading (that is not a second word)
            covered = []
            for b in range(int(w.y0 // 10), int(w.y1 // 10) + 1):
                for s in band.get(b, ()):
                    cx, cy = (s.x0 + s.x1) / 2, (s.y0 + s.y1) / 2
                    if (s.var != w.var and s.text != w.text
                            and w.x0 <= cx <= w.x1 and w.y0 <= cy <= w.y1):
                        covered.append(s)
            # two of them in separate lines (one above the other, without overlapping vertically)
            if any(a.y1 <= c.y0 for a in covered for c in covered):
                continue
        out.append(w)
    return out


def _clusters(words):
    """Groups of readings from different variants at the same spot (_same_spot, connected through chains), in the
    order of their first word. Only pairs that overlap in x and y are compared (otherwise it is never the
    same spot): sorted by x per band of 10 pt, each pair only in the first band they share."""
    parent = list(range(len(words)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    band, first = collections.defaultdict(list), []
    for i, w in enumerate(words):
        b0 = int(w.y0 // 10)
        first.append(b0)
        for b in range(b0, int(w.y1 // 10) + 1):
            band[b].append(i)
    for b, idx in band.items():
        idx.sort(key=lambda i: words[i].x0)
        active = []                                    # earlier words of the band that reach further to the right
        for i in idx:
            wi = words[i]
            active = [j for j in active if words[j].x1 > wi.x0]
            for j in active:
                wj = words[j]
                if (first[i] == b or first[j] == b) and wi.var != wj.var and _same_spot(wi, wj):
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[ri] = rj
            active.append(i)
    groups = collections.defaultdict(list)
    for i in range(len(words)):
        groups[find(i)].append(words[i])
    return list(groups.values())


def _reading_key(w):
    return {0: w.x0, 180: -w.x1, 90: -w.y1, 270: w.y0}[w.rot]


def _all_valid(ws):
    # remains of hyphenation at the end of a line ("Umgebungstem-") are not whole words -> no bonus
    return all(lexicon.is_valid(w.text) and not w.text.endswith("-") for w in ws)


def _span(ws):
    """Extent of a group of words in reading direction (reading of one variant or a whole cluster)."""
    horiz = sum(1 for w in ws if w.rot in (0, 180)) >= len(ws) / 2
    if horiz:
        return max(w.x1 for w in ws) - min(w.x0 for w in ws)
    return max(w.y1 for w in ws) - min(w.y0 for w in ws)


def vote(words, weights, valid_bonus=0.6, min_single_conf=40):
    """Chooses the best reading across all variants for each word position.
    weights: weight per variant. Returns the chosen words (with the confidence of the winners)."""
    out = []
    # Readings that are far too wide for their number of characters (a "2" across half a line, read from
    # specks) are not text; they must not displace good readings at the same spot.
    words = [w for w in words if _MATH.fullmatch(w.text) or
             _extent(w)[0] / max(len(w.text), 1) <= 2.5 * max(_extent(w)[1], 1e-3)]
    words = _drop_multiline(words)
    for g in _clusters(words):
        by_var = collections.defaultdict(list)
        for w in g:
            by_var[w.var].append(w)
        hyps = {}
        for v, ws in by_var.items():
            # Do not mix vertical and horizontal readings: majority direction of the variant
            ws.sort(key=_reading_key)
            key = " ".join(w.text for w in ws)
            conf = sum(w.conf for w in ws) / len(ws)
            h = hyps.setdefault(key, [0.0, ws, 0, conf, 0.0])
            h[0] += weights.get(v, 1.0) * max(conf, 0) / 100
            h[2] += 1
            h[3] = max(h[3], conf)
            if weights.get(v, 1.0) * conf > h[4]:
                h[1], h[4] = ws, weights.get(v, 1.0) * conf   # use the positions of the most reliable reading
        # Coverage: a reading that only explains a small part of the spot (a point, part of a word) counts
        # accordingly less than one that covers the whole word ("vesto" < "finvesto").
        span = max(_span(g), 1e-3)
        # If main variants have seen horizontal text here (wide box, several characters), sideways readings are
        # unlikely (a "2" lying on its side looks like an "N").
        # The same applies if a main variant has read a valid horizontal character here with confidence
        # (table column "3" that gives "WW" when read sideways).
        horizontal = any(ws[0].var < 10 and all(w.rot == 0 for w in ws)
                         and ((len(key) >= 2 and (max(w.x1 for w in ws) - min(w.x0 for w in ws))
                               >= 1.2 * (max(w.y1 for w in ws) - min(w.y0 for w in ws)))
                              or (cf >= 90 and _all_valid(ws)))
                         for key, (sc, ws, nv, cf, _) in hyps.items())
        # If at least two variants have read the same valid word or number here with confidence, an invalid reading
        # (matrix digit "1" next to the bracket as "N" or "©") is worth only half as much.
        sure_valid = any(nv >= 2 and cf >= 90 and _all_valid(ws) for sc, ws, nv, cf, _ in hyps.values())
        # A certain, valid upright reading (main variant or deliberate upright second reading) makes short
        # sideways readings at the same spot unlikely ("0" instead of "©").
        upright_sure = any((ws[0].var < 10 or ws[0].var == 22) and all(w.rot == 0 for w in ws) and cf >= 90
                           and _all_valid(ws) for sc, ws, nv, cf, _ in hyps.values())
        for key, h in hyps.items():
            valid = _all_valid(h[1])
            if valid:
                h[0] += valid_bonus
            elif sure_valid:
                h[0] *= 0.5
            h[0] *= min(1.0, _span(h[1]) / span) ** 0.5
            if any(w.rot in (90, 270) for w in h[1]):
                if horizontal or (upright_sure and all(len(lexicon.core_of(w.text)) <= 3 for w in h[1])):
                    h[0] *= 0.25
        key, (score, ws, n_var, conf, _) = max(hyps.items(), key=lambda kv: kv[1][0])
        if len(by_var) == 1 and conf < min_single_conf and not _all_valid(ws):
            continue    # only one variant has seen something here, uncertain and not a word -> noise
        anchor = min(w.order for w in by_var[0]) if 0 in by_var else None
        for k, w in enumerate(ws):
            order = (anchor[0], anchor[1], k) if anchor else None
            out.append(Word(w.text, conf if n_var > 1 else w.conf, w.x0, w.y0, w.x1, w.y1, w.rot,
                            w.var, w.line, w.lbox, order, n_var))
    return out


def reading_order(words):
    """Sorts words into reading order. Words with an anchor (from variant 0) keep Tesseract's
    order; the others are placed next to the nearest anchored word of the same line. (A quick order to
    look at neighbours; the text layer has a better one of its own, see word_order.py.)"""
    anchored = [w for w in words if w.order is not None]
    place = {id(w): w.order for w in words}
    # Words of a recognized formula line without an anchor stay together and in the order of the formula: only the first one
    # looks for a place, the others follow it (ordered one by one by position, "√(7x + 11) = x - 3" became "- √(7x + 11) 3 = x")
    formula_lines = collections.defaultdict(list)
    for w in words:
        if w.order is None and isinstance(w.line, tuple) and len(w.line) == 3 and w.line[0] == "F":
            formula_lines[w.line].append(w)
    following = {id(w) for ws in formula_lines.values() for w in ws[1:]}
    for w in words:
        if w.order is not None or id(w) in following:
            continue
        best, best_d = None, None
        for a in anchored:
            if a.rot != w.rot:
                continue
            if w.rot in (0, 180):
                ov = min(a.y1, w.y1) - max(a.y0, w.y0)
                if ov < 0.5 * min(a.y1 - a.y0, w.y1 - w.y0):
                    continue
                d = w.x0 - a.x1 if w.rot == 0 else a.x0 - w.x1
            else:
                ov = min(a.x1, w.x1) - max(a.x0, w.x0)
                if ov < 0.5 * min(a.x1 - a.x0, w.x1 - w.x0):
                    continue
                d = (w.y0 - a.y1) if w.rot == 270 else (a.y0 - w.y1)
            score = d if d >= -1 else 1e5 - d          # preferred: neighbour to the left of it (in reading direction)
            if best_d is None or score < best_d:
                best, best_d = a, score
        if best is None:
            place[id(w)] = (10 ** 6, round(w.y0), round(w.x0))
        else:
            after = best_d < 1e5
            place[id(w)] = best.order + ((0.5,) if after else (-0.5,))
    for ws in formula_lines.values():
        head = place[id(ws[0])]
        for k, w in enumerate(ws):
            place[id(w)] = head + (k,)
    return sorted(words, key=lambda w: place[id(w)])


def dedupe(words):
    """Removes duplicates within one variant (overlapping crops)."""
    out = []
    by_var = collections.defaultdict(list)
    for w in words:
        dup = False
        for o in by_var[w.var]:
            ix = min(o.x1, w.x1) - max(o.x0, w.x0)
            iy = min(o.y1, w.y1) - max(o.y0, w.y0)
            if ix > 0 and iy > 0 and ix * iy > 0.5 * min((o.x1 - o.x0) * (o.y1 - o.y0), (w.x1 - w.x0) * (w.y1 - w.y0)):
                dup = True
                if w.conf > o.conf:   # keep the better reading
                    o.text, o.conf = w.text, w.conf
                break
        if not dup:
            by_var[w.var].append(w)
            out.append(w)
    return out


_CODE = re.compile(r"[A-ZÄÖÜ][A-Za-z]{0,2}-?\d{1,4}[a-z]?")    # identifiers such as P1, F2, A4, B12, KW23


_SHORT_NUMBER = re.compile(r"[-+—–−]?\d{1,3}(?:[.,]\d{1,3})?")


def _number_in_row(w, numbers):
    """Short number from a crop of the second reading that is part of a row of numbers (matrix, table): at least
    two other numbers of the same type size at the same height nearby. There, a lower confidence is enough than for
    single characters elsewhere, because Tesseract mostly reads a single digit in a crop correctly, but often with a
    confidence below 85."""
    if w.rot != 0 or w.var not in (21, 22) or w.conf < 60 or not _SHORT_NUMBER.fullmatch(w.text):
        return False
    h, cy = w.y1 - w.y0, (w.y0 + w.y1) / 2
    n = 0
    for o in numbers:
        oh = o.y1 - o.y0
        if (o is w or not 0.6 * h <= oh <= 1.6 * h or abs((o.y0 + o.y1) / 2 - cy) > 0.35 * h
                or (o.x1 > w.x0 and o.x0 < w.x1)                    # the same spot (another reading)
                or min(abs(o.x0 - w.x1), abs(w.x0 - o.x1)) > 8 * h):
            continue
        n += 1
        if n >= 2:
            return True
    return False


def good_extra_word(w):
    """Strict filter for words from stage 2 (rotated/inverted variants rather give noise)."""
    core = lexicon.core_of(w.text)
    if not core or sum(c.isalnum() for c in core) / len(core) < 0.75:
        return False
    if w.rot in (90, 270) and len(core) <= 2 and (w.y1 - w.y0) <= (w.x1 - w.x0):
        return False                   # "vertical" short word in a wide box = horizontal text read sideways
    code = bool(_CODE.fullmatch(core))
    if code and w.rot == 0:
        return w.conf >= 60            # labels in graphics (P1, F2 …) are often set bold/small
    valid = lexicon.is_valid(w.text) or code
    if len(core) <= 2:                 # single letter (axis or image label "H", "N") only if very certain
        return (valid and w.conf >= 85) or (len(core) == 1 and core.isalpha() and w.conf >= 90)
    if any(c.isalpha() for c in core) and any(c.isdigit() for c in core) and len(core) < 5 and not valid:
        return False
    return w.conf >= (60 if valid else 80)


# --------------------------------------------------------------------------------------------
# Post-processing
# --------------------------------------------------------------------------------------------

_MATH = re.compile(r"[=+\-−–·×÷→←↔<>≤≥±%°~/≈≠]{1,3}")
_BOX_LETTERS = re.compile(r"[ILlUuHNEJT|\[\]()1!]+")   # this is how Tesseract "reads" lines and boxes
_ROMAN = re.compile(r"(?=[MDCLXVI])M{0,3}(C[MD]|D?C{0,3})(X[CL]|L?X{0,3})(I[XV]|V?I{0,3})")


def _extent(w):
    """(extent in reading direction, across it)"""
    return (w.x1 - w.x0, w.y1 - w.y0) if w.rot in (0, 180) else (w.y1 - w.y0, w.x1 - w.x0)


def _solid(gray, scale, w, ref):
    """Does the "text" in the box mostly consist of filled symbols (▲, ●, ■), or of no strokes at all?
    Such shapes are convex and without gaps (filling compared with their convex hull > 90 %) and about as wide as
    high. Letters have holes or indentations (P, 2, m), straight strokes (I, l, 1) are much narrower than
    high. Small characters ("=", points) are not checked."""
    if gray is None:
        return False
    x0, y0 = max(0, int(w.x0 * scale)), max(0, int(w.y0 * scale))
    x1, y1 = int(w.x1 * scale) + 1, int(w.y1 * scale) + 1
    crop = gray[y0:y1, x0:x1]
    if crop.size < 16:
        return False
    ink = (crop < (int(crop.min()) + int(crop.max())) // 2).astype(np.uint8)
    total = int(ink.sum())
    if total < 0.04 * crop.size:
        return True                                  # practically no text in the box (a grey field, for example)
    k = max(3, int(0.25 * ref * scale) | 1)          # detach thin lines (attached to a triangle, for example)
    ink = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    solid = 0
    for i in range(1, n):
        cx, cy, cw, ch, area = stats[i]
        if ch < 0.5 * ref * scale or not 0.6 <= cw / ch <= 4.0:
            continue
        sub = (lab[cy:cy + ch, cx:cx + cw] == i).astype(np.uint8)
        contours, _ = cv2.findContours(sub, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        hull = cv2.contourArea(cv2.convexHull(max(contours, key=cv2.contourArea)))
        if hull > 0 and area / hull > 0.9:
            solid += area
    return total > 0 and solid > 0.4 * total


_BULLET_LIKE = {"+", "*", "e", "o", "°", "«", "»", "©", "®", "¢", "@", "m", "•"}


def _diagonal_stroke(gray, scale, w):
    """Does the reading only consist of a slanted, straight stroke (piece of a dashed line)?"""
    if gray is None:
        return False
    x0, y0 = max(0, int(w.x0 * scale) - 1), max(0, int(w.y0 * scale) - 1)
    crop = gray[y0:int(w.y1 * scale) + 2, x0:int(w.x1 * scale) + 2]
    if crop.size < 16 or int(crop.max()) - int(crop.min()) < 60:
        return False
    ink = (crop < (int(crop.min()) + int(crop.max())) // 2).astype(np.uint8)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    if n < 2:
        return False
    k = 1 + int(np.argmax(stats[1:, 4]))
    if stats[1:, 4].sum() - stats[k, 4] > 0.2 * stats[k, 4]:
        return False                                   # several parts -> rather text
    pts = cv2.findNonZero((lab == k).astype(np.uint8))
    (cx, cy), (a, b), angle = cv2.minAreaRect(pts)
    long_, short = max(a, b), max(min(a, b), 1.0)
    if long_ < 3 * short:
        return False                                   # not shaped like a stroke
    ang = angle % 90
    return 20 <= ang <= 70                             # slanted (vertical/horizontal would be "l", "1", "-")


def _is_dot(gray, scale, w):
    """Is the reading a filled round dot (bullet •)?"""
    if gray is None:
        return False
    x0, y0 = max(0, int(w.x0 * scale) - 1), max(0, int(w.y0 * scale) - 1)
    crop = gray[y0:int(w.y1 * scale) + 2, x0:int(w.x1 * scale) + 2]
    if crop.size < 9:
        return False
    ink = (crop < (int(crop.min()) + int(crop.max())) // 2).astype(np.uint8)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    if n < 2:
        return False
    k = 1 + int(np.argmax(stats[1:, 4]))
    cx, cy, cw, ch, area = stats[k]
    if stats[1:, 4].sum() - area > 0.15 * area:        # more than just specks next to it
        return False
    if not 0.7 <= cw / max(ch, 1) <= 1.4:
        return False
    contours, _ = cv2.findContours((lab == k).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    hull = cv2.contourArea(cv2.convexHull(max(contours, key=cv2.contourArea)))
    return hull > 0 and area / hull > 0.85 and area > 0.6 * cw * ch


def _mask_size(mask_rects):
    """Typical height of the real text of the page (reference for plausible if the page itself has too little certain text)."""
    sizes = sorted(r[3] - r[1] for r in mask_rects) or [10.0]
    return sizes[len(sizes) // 2]


COVER_SHARE = 0.6        # this much of a covered real character has to be inside a word box (see _cover_remains)


def _cover_remains(x0, y0, x1, y1, m):
    """Is a covered real character (m: character boxes in pt as an n×4 array) mostly inside the box (x0, y0, x1, y1)?
    Then the recognition has not read any new text there but a remainder of the covering: the circle around a covered digit
    (numbered circles of a sequence of steps: "©", "QQ00QÖ0Q&2000"), the bar around covered light text (dark table
    headers: "=", "MM", "___5_._N___"), or the real text once more. On a lecture with real text all 31 recognized
    "words" were such remainders, and this check catches 29 of them."""
    if m is None or not len(m):
        return False
    bx = np.clip(np.minimum(m[:, 2], x1) - np.maximum(m[:, 0], x0), 0, None)
    by = np.clip(np.minimum(m[:, 3], y1) - np.maximum(m[:, 1], y0), 0, None)
    return bool((bx * by >= COVER_SHARE * (m[:, 2] - m[:, 0]) * (m[:, 3] - m[:, 1])).any())


def plausible(words, page_w, page_h, mask_rects, gray=None, scale=1.0):
    """Discards readings that do not fit text in geometry or content (typical of lines, boxes and
    graphics): impossible character widths, huge "words", box letters, symbols read as
    letters (filled triangles, circles)."""
    sizes = sorted(_extent(w)[1] for w in words
                   if w.conf >= 80 and len(lexicon.core_of(w.text)) >= 3 and lexicon.is_valid(w.text))
    ref = sizes[len(sizes) // 2] if len(sizes) >= 5 else _mask_size(mask_rects)
    page = pymupdf.Rect(0, 0, page_w, page_h)
    real = np.asarray(mask_rects, float).reshape(-1, 4) if mask_rects else None
    out = []
    for w in words:
        r = pymupdf.Rect(w.x0, w.y0, w.x1, w.y1)
        inside = r & page
        if r.is_empty or inside.get_area() < 0.5 * r.get_area():
            continue                                   # (mostly) outside the page
        w.x0, w.y0, w.x1, w.y1 = inside.x0, inside.y0, inside.x1, inside.y1
        if _cover_remains(w.x0, w.y0, w.x1, w.y1, real):
            continue                                   # remainder of covering real text (circle, bar) or duplicate
        core = lexicon.core_of(w.text) or w.text
        along, across = _extent(w)
        if ((w.text in _BULLET_LIKE or (w.text == "." and across >= 0.3 * ref))   # "." only if larger than a point
                and across <= 0.9 * ref and _is_dot(gray, scale, w)):
            w.text = "•"                               # bullet (Tesseract reads "+", "*", "e" …)
            out.append(w)
            continue
        ratio = along / max(len(w.text), 1) / max(across, 1e-3)
        math = _MATH.fullmatch(w.text) and w.support >= 2 and w.conf >= 80   # "=", "–" are flat and wide
        if not math and (ratio > 1.6 or (len(w.text) >= 2 and ratio < 0.12)):
            continue                                   # characters far too wide/narrow for their height
        if across > 4 * ref and len(core) <= 3 and not (w.conf >= 90 and lexicon.is_german(core)):
            continue                                   # huge short "word" (from a frame, for example)
        if across > 5 * ref and not (w.conf >= 90 and lexicon.is_german(core)):
            continue                                   # much larger than any text on the page (graphic)
        if sum(c in "OoQ°" for c in core) >= 0.6 * len(core) and not (len(core) >= 3 and lexicon.is_german(core)):
            continue                                   # circles read as "O", "Q"
        if len(core) <= 3 and core not in ("/", "\\") and _diagonal_stroke(gray, scale, w):
            continue                                   # stroke of a slanted (dashed) line as "x", "7"
        if len(core) <= 3 and not core.isdigit() and not math and _solid(gray, scale, w, ref):
            continue                                   # filled symbol (▲, ●) read as a letter
        if across < 0.35 * ref and not math:
            continue                                   # much smaller than any text (dots, crumbs), except "=", "+" …
        if (len(core) >= 2 and _BOX_LETTERS.fullmatch(core) and not core.isdigit()
                and not (len(core) >= 3 and lexicon.is_german(core) and w.conf >= 60) and not _ROMAN.fullmatch(core)):
            continue                                   # "IL", "HN", "LuLu" … from boxes/lines
        if len(core) == 1 and w.support < 2 and w.conf < (40 if core in "§%&€$#" else 60):
            continue                                   # single uncertain character, only from one variant
        if len(core) <= 3 and w.support < 2 and w.conf < 50 and not core.isdigit():
            continue                                   # short, very uncertain word from only one variant
                                                       # ("ba", "bl" on dashed lines)
        out.append(w)
    # Uncertain readings in photos (aerial images, circuit boards …): Tesseract often finds "letters" in the texture
    # (N, A, 4, DEN …). Photos are recognized by their many shades of grey; graphics, tables, logos, formulas and
    # scans consist of only a few (background, area colours, text).
    keep = []
    for w in out:
        core = lexicon.core_of(w.text) or w.text
        strong = len(core) >= 5 and w.conf >= 85 and lexicon.is_valid(w.text)
        weak = w.var >= 10 or (w.support == 1 and len(core) <= 3)     # only second reading or a single reading
        if weak and not strong and _tone_concentration(gray, scale, w) < 0.4:
            continue
        keep.append(w)
    return keep


def _tone_concentration(gray, scale, w):
    """Share of the surroundings (margin of 3 character heights) that falls on the three most frequent grey levels."""
    if gray is None:
        return 1.0
    along, across = _extent(w)
    m = max(3 * across, 6)
    x0, y0 = max(0, int((w.x0 - m) * scale)), max(0, int((w.y0 - m) * scale))
    x1, y1 = int((w.x1 + m) * scale) + 1, int((w.y1 + m) * scale) + 1
    crop = gray[y0:y1, x0:x1]
    if crop.size == 0:
        return 1.0
    hist = np.bincount((crop // 8).ravel(), minlength=32)
    return float(np.sort(hist)[-3:].sum() / hist.sum())


_SYMBOLS = {"=»": "→", "—»": "→", "-»": "→", "«=": "←", "«—": "←"}
_CODE_LIKE = re.compile(r"[a-z]\.[a-z]+\(|[(=\[{][“”]")      # scan.export(…  (“…  =“…
_NUM_WITH_BAR = re.compile(r"^[|!]*([+-]?\d[\d.,]*\d)[|!]+$|^[|!]+([+-]?\d[\d.,]*\d)$")
_NEG_NUMBER = re.compile(r"[-—–‒−]{1,2}(\d[\d.,]*)")    # minus read as a dash: "—1", "-—2"


_UNDERLINED = re.compile(r"_+([^_]+)_*|([^_]+)_+")


def postprocess(words, space_in=None):
    """Correct umlauts/ß and join separated words ('C elsius' -> 'Celsius'). space_in: see _split_glued"""
    # Mostly an English page? Then nothing is turned into German ("fur" -> "für", "Uber" -> "Über"), and the English I is restored
    # ("|" -> "I" by position was disproved on the test set 2026-12-03: lines of tables became "I")
    english_page = lexicon.english_page(w.text for w in words)
    for w in words:
        w.text = _SYMBOLS.get(w.text, w.text)  # typical readings of arrows
        m = _UNDERLINED.fullmatch(w.text)      # "_religiös": the line of a table next to the word
        if m and lexicon.is_valid(m[1] or m[2]):
            w.text = m[1] or m[2]
        m = _NUM_WITH_BAR.match(w.text)       # "1.234,56|" -> "1.234,56" (rest of the line of a table)
        if m:
            w.text = m.group(1) or m.group(2)
        m = _NEG_NUMBER.fullmatch(w.text)     # "-1" throughout (this is how a search finds negative numbers)
        if m:
            w.text = "-" + m.group(1)
        w.text = lexicon.correct(w.text, w.conf, english=english_page)
        if _CODE_LIKE.search(w.text) and ("”" in w.text or "“" in w.text) and "„" not in w.text:
            w.text = w.text.replace("”", '"').replace("“", '"')   # program code: straight quotation marks
    # Post-processing by position (joining, separating, untangling) calculates in reading direction: words of
    # rotated lines (scanned sideways or upside down) are temporarily put upright for it.
    out = []
    for rot in sorted({w.rot for w in words}):
        group = [w for w in words if w.rot == rot]
        if rot not in (0, 90, 180, 270):
            out.extend(group)
            continue
        _reorient(group, rot, upright=True)
        group = _postprocess_upright(group, space_in if rot == 0 else None)
        _reorient(group, rot, upright=False)
        out.extend(group)
    _fix_decimal_points(out)
    return out


def _turn_box(b, rot, upright):
    """Rectangle into a coordinate system with a horizontal reading direction (upright) and back.
    Reading direction per rotation as in _DIR: 90 = from bottom to top, 180 = upside down, 270 = from top to bottom."""
    x0, y0, x1, y1 = b
    if upright:
        return {90: (-y1, x0, -y0, x1), 180: (-x1, -y1, -x0, -y0), 270: (y0, -x1, y1, -x0)}[rot]
    return {90: (y0, -x1, y1, -x0), 180: (-x1, -y1, -x0, -y0), 270: (-y1, x0, -y0, x1)}[rot]


def _reorient(words, rot, upright):
    if not rot:
        return
    for w in words:
        w.x0, w.y0, w.x1, w.y1 = _turn_box((w.x0, w.y0, w.x1, w.y1), rot, upright)
        if w.lbox:
            w.lbox = _turn_box(w.lbox, rot, upright)
        w.rot = 0 if upright else rot


# "AI" and "KI" (artificial intelligence, künstliche Intelligenz): in Arial and many other fonts the capital I and the small l look exactly the same,
# and Tesseract deu always reads "Al" and "Kl" then (62 of 21,600 words of the development pages, by far the most frequent mistake).
_AI_TAIL = r"(|['’]s|[-–—/][^\W\d_].*?|-)([^\w-]*)"
_AI_TOKEN = re.compile(r"([^\w]*|[^\w]*[^\W\d_]*[a-zäöüß]{3}(?:[-–]|\.))([AK])l" + _AI_TAIL)          # also "Chat-Kl", "Character.Al"
_AI_ENDING = re.compile(r"([^\w]*(?:[A-Z]?[a-z]{2,}|(?:[A-Z][a-z]+)+|x))Al" + _AI_TAIL)            # "GenAl", "OpenAl-Team", not the alloys "TiAl", "NiAl"
_ALLOY = re.compile(r"[^\w]*(?:[A-Z][a-z]?)+Al[^\w]*")
_ELEMENTS = {"Mg", "Si", "Cu", "Fe", "Zn", "Ti", "Cr", "Mn", "Ni", "Ca", "Na", "Ag", "Pb", "Sn", "Zr", "Ga", "Li", "Mo", "Co"}
_AL_NAMES = {"gore", "capone", "pacino", "bundy", "franken", "jarreau", "jolson", "jazeera", "roker", "sharpton", "yankovic", "hirschfeld", "unser", "green",
             "qaida", "qaeda", "bano"}
_ARABIC = re.compile(r"[^\w]*(?:[ae]l-[A-Z].*|ibn|Ibn|Abu)[^\w]*")
_ROMANCE = {"di", "che", "il", "della", "delle", "gli", "nel", "sono", "è", "el", "los", "las", "que", "y", "por", "para", "como", "una", "nella", "alla", "și", "din", "este"}


def fix_ai(words):
    """Words of a page: "Al" and "Kl" on their own or next to a hyphen become "AI" and "KI", unless the page is about aluminium or in a language where
    "Al" is a word, a name follows ("Al Gore", "Al-Qaida"), or it is the abbreviation of Klasse ("Kl. 5").
    Checked on 38 Wikipedia articles that were not used for writing it: 405 of 424 places right, 1 wrong change (17 of 200 in articles about people and
    places called Al)."""
    def plain(w):                                          # not in formulas ("Al" for A · l); the handwriting models know the word themselves
        return w.var not in (FORMULA_VAR, VL_VAR)
    if not any(plain(w) and (_AI_TOKEN.fullmatch(w.text) or _AI_ENDING.fullmatch(w.text)) for w in words):
        return
    texts = [w.text for w in words]
    cores = collections.Counter(lexicon.core_of(t) for t in texts)
    metal = any("alumini" in c.lower() or "aluminum" in c.lower() or re.match(r"Al\d", c) for c in cores) or len(_ELEMENTS.intersection(cores)) >= 3
    ordered = reading_order(words)
    other = (sum(k for c, k in cores.items() if c.lower() in _ROMANCE) > 0.04 * len(texts) or any(_ARABIC.fullmatch(t) for t in texts)
             or any(lexicon.core_of(a.text) == "Al" and lexicon.core_of(b.text).lower() in _AL_NAMES for a, b in zip(ordered, ordered[1:])))

    def name(t):
        t = re.sub(r"['’]?s$", "", t).lower() if t[:1].isupper() else ""
        return t in _AL_NAMES or t and not lexicon.is_valid(t.capitalize())
    for before, w, after in zip([None] + ordered, ordered, ordered[1:] + [None]):
        if not plain(w):
            continue
        m = _AI_ENDING.fullmatch(w.text)
        if m:
            if not metal and not _ALLOY.fullmatch(w.text):
                w.text = f"{m[1]}AI{m[2]}{m[3]}"
            continue
        m = _AI_TOKEN.fullmatch(w.text)
        if not m:
            continue
        letter, tail, end = m[2], m[3], m[4]
        earlier, later = (lexicon.core_of(x.text) if x is not None else "" for x in (before, after))
        if tail == "-":                                    # end of a line: "Al-" + "gorithmus", but "Kl-" + "Kompetenzen", "Kl- und"
            if not later[:1].isupper() and later not in ("und", "oder", "bzw", "sowie", "and", "or"):
                continue
        elif tail[:1] in ("-", "–", "—", "/") and tail:
            part = re.match(r"[^\W\d_]+", tail[1:])[0]
            if not (lexicon.is_valid(part) or lexicon.is_valid(tail[1:])) or letter == "A" and name(part):
                continue
        elif letter == "K" and (later[:1].isdigit() or end[:1] == "." and (later[:1].islower() or earlier[:1].isdigit())):
            continue
        if letter == "A" and (metal or other or earlier in ("El", "et") or not tail and not end and name(later)):
            continue
        w.text = f"{m[1]}{letter}I{tail}{end}"


def _postprocess_upright(words, space_in=None):
    """Join separated words and numbers, separate words glued together; for words with a
    horizontal reading direction (rot 0)."""
    by_line = collections.defaultdict(list)
    for w in words:
        by_line[w.line].append(w)
    out = []
    for line, ws in by_line.items():
        ws.sort(key=_reading_key)
        merged = [ws[0]]
        for w in ws[1:]:
            p = merged[-1]
            if p.rot == w.rot == 0:
                h = min(p.y1 - p.y0, w.y1 - w.y0)
                gap = w.x0 - p.x1
                joined = p.text + w.text
                if (gap < 0.35 * h and not (lexicon.is_valid(p.text) and lexicon.is_valid(w.text))
                        and lexicon.is_valid(joined) and lexicon.core_of(joined) == joined.strip(",.;:")):
                    # support like confidence: as certain as the weaker part (readers.worthwhile counts it)
                    merged[-1] = Word(joined, min(p.conf, w.conf), p.x0, min(p.y0, w.y0), w.x1, max(p.y1, w.y1),
                                      0, p.var, p.line, p.lbox, p.order if p.order is not None else w.order,
                                      min(p.support, w.support))
                    continue
            merged.append(w)
        out.extend(merged)
    out = _join_numbers(out)
    out = [part for w in out for part in _split_glued(w, space_in)]
    _fix_page_ref(out)
    _fix_paragraph_refs(out)
    _fix_micro(out)
    _untangle(out)
    return out


_PARA_ALONE = re.compile(r"([(\[]?)(8|88|\$|\$\$|&)")
_PARA_TARGET = re.compile(r"\d{1,4}[a-z]?[.,;:)]*")


def _fix_paragraph_refs(words):
    """References "(8 145", "88 145 ff.": Tesseract read the "§" as "8", and the check of its descender (_fix_paragraph_sign)
    did not catch it. Before a number it is a paragraph sign if the page also contains "§" read with confidence."""
    hor = sorted((w for w in words if w.rot == 0), key=lambda w: w.x0)
    if not any("§" in w.text for w in hor):
        return
    for w in hor:
        m = _PARA_ALONE.fullmatch(w.text)
        if not m:
            continue
        h = w.y1 - w.y0
        nxt = min((o for o in hor if o is not w and 0 <= o.x0 - w.x1 < 1.5 * h
                   and min(o.y1, w.y1) - max(o.y0, w.y0) > 0.5 * min(h, o.y1 - o.y0)), key=lambda o: o.x0, default=None)
        if nxt is not None and _PARA_TARGET.fullmatch(nxt.text):
            w.text = m.group(1) + ("§§" if len(m.group(2)) == 2 else "§")


_MICRO_MISREAD = {"um", "Um", "pm"}
_NUMBER_BEFORE_UNIT = re.compile(r"[-+]?\d[\d.,]*")


def _fix_micro(words):
    """Both engines read "µ" as "u" or "p": if a page has at least two "<number> um" (wavelengths in
    diagrams), they are micrometres; a single one may be German prose ("von 10 um 5 erhöht")."""
    hor = sorted((w for w in words if w.rot == 0), key=lambda w: w.x0)
    found = []
    for w in hor:
        if w.text in _MICRO_MISREAD:
            h = w.y1 - w.y0
            if any(_NUMBER_BEFORE_UNIT.fullmatch(o.text) and 0 <= w.x0 - o.x1 < 1.5 * h
                   and min(o.y1, w.y1) - max(o.y0, w.y0) > 0.5 * min(h, o.y1 - o.y0) for o in hor):
                found.append(w)
    if len(found) >= 2:
        for w in found:
            w.text = "µm"


def _fix_page_ref(words):
    """References "…(2015), S. 94": Tesseract often reads the "S." before a page number as "5."."""
    hor = sorted((w for w in words if w.rot == 0), key=lambda w: w.x0)
    for i, w in enumerate(hor):
        if w.text != "5.":
            continue
        h = w.y1 - w.y0
        line = [o for o in hor if o is not w and min(o.y1, w.y1) - max(o.y0, w.y0) > 0.5 * min(h, o.y1 - o.y0)]
        nxt = min((o for o in line if 0 <= o.x0 - w.x1 < 1.5 * h), key=lambda o: o.x0, default=None)
        prev = max((o for o in line if 0 <= w.x0 - o.x1 < 1.5 * h), key=lambda o: o.x1, default=None)
        if (nxt is not None and re.fullmatch(r"\d{1,4}(-\d{1,4})?[.,;)]?", nxt.text)
                and prev is not None and prev.text.endswith(",")):
            w.text = "S."


_NUM_HEAD = re.compile(r"^[+-]?\d[\d.,]*[.,:;]$")        # "16." "52.319," "07.12." ("22.05:" = misread point)
_NUM_TAIL = re.compile(r"^\d[\d.,]*[.,;:]?$")
_NUM_WHOLE = re.compile(r"^[+-]?(\d{1,3}(\.\d{3})+(,\d+)?|\d+,\d+|\d{1,2}\.\d{1,2}\.(\d{2}|\d{4}))$")
_NUM_SURE = re.compile(r"^[+-]?(\d{1,3}(\.\d{3})+,\d{2}|\d{1,2}\.\d{1,2}\.\d{4})$")   # amount, date


def _num_head_fix(t):
    """Misread separator at the end of a part of a number: ":" -> ".", ";" -> ","."""
    return t[:-1] + {":": ".", ";": ","}.get(t[-1], t[-1])


def _join_numbers(words):
    """Joins numbers that Tesseract has separated after a point or comma ("07.12." + "2022",
    "52.319," + "04") if the gap is small (not a space) and a valid number results;
    if it gives a complete amount or a date, the gap may be a little larger (faxes, scans)."""
    hor = sorted((w for w in words if w.rot == 0), key=lambda w: w.x0)
    drop = set()
    for i, a in enumerate(hor):
        if id(a) in drop or not _NUM_HEAD.match(a.text):
            continue
        for b in hor[i + 1:]:
            if b.x0 - a.x1 > 0.6 * (a.y1 - a.y0):
                break
            h = min(a.y1 - a.y0, b.y1 - b.y0)
            if (id(b) in drop or min(a.y1, b.y1) - max(a.y0, b.y0) < 0.6 * h
                    or not -0.1 * h < b.x0 - a.x1 < 0.4 * h or not _NUM_TAIL.match(b.text)):
                continue
            joined = _num_head_fix(a.text) + b.text
            core = joined.rstrip(".,;:")
            if b.x0 - a.x1 >= 0.22 * h and not _NUM_SURE.match(core):
                break
            if not (_NUM_WHOLE.match(core) or (_NUM_HEAD.match(joined) and joined.count(".") < 3)):
                break
            a.text, a.x1, a.y0, a.y1 = joined, b.x1, min(a.y0, b.y0), max(a.y1, b.y1)
            a.conf, a.support = min(a.conf, b.conf), min(a.support, b.support)
            drop.add(id(b))
            if not _NUM_HEAD.match(a.text):
                break                                    # finished, otherwise append the next piece ("21." "02." "2026")
    return [w for w in words if id(w) not in drop]


def _untangle(words):
    """Overlapping words of the same line (from different variants, such as "für" + "quality." with a box that is
    too wide) are moved apart; otherwise they merge into "fürquality." in the PDF."""
    hor = sorted((w for w in words if w.rot == 0), key=lambda w: w.x0)
    for i, a in enumerate(hor):
        for b in hor[i + 1:]:
            if b.x0 >= a.x1:
                break
            ha, hb = a.y1 - a.y0, b.y1 - b.y0
            if min(a.y1, b.y1) - max(a.y0, b.y0) < 0.5 * min(ha, hb):
                continue                                    # another line
            gap = 0.15 * min(ha, hb)
            wa, wb = a.x1 - a.x0, b.x1 - b.x0
            if b.x1 <= a.x1:                                # b is inside a: only resolve it at the edge
                if b.x0 - a.x0 < 0.25 * wa and a.x1 - b.x1 > 0.4 * wa:
                    a.x0 = b.x1 + gap                       # b at the left edge of a
                elif a.x1 - b.x1 < 0.25 * wa and b.x0 - a.x0 > 0.4 * wa:
                    a.x1 = b.x0 - gap                       # b at the right edge of a
            elif a.x1 - b.x0 < 0.6 * min(wa, wb):           # partial overlap: divide it in the middle
                m = (a.x1 + b.x0) / 2
                a.x1, b.x0 = m - gap / 2, m + gap / 2


_LETTERS = "A-Za-zÄÖÜäöüß"
_GLUE_WORD_NUM = re.compile(rf"^([{_LETTERS}][{_LETTERS}-]{{3,}}[.,;:]?)([+-]?\d{{1,3}}(?:\.\d{{3}})*,\d+|\d{{3,}})$")
_GLUE_NUM_WORD = re.compile(rf"^([+-]?\d{{1,3}}(?:\.\d{{3}})*,\d+|\d{{3,}})([{_LETTERS}][{_LETTERS}-]{{3,}}[.,;:]?)$")


def _space_in(gray, scale):
    """-> function(word, share): does the image show a space at about this share of the width of the word? (none in names such as "GreenComp")"""
    def space_in(w, share):
        h, x = (w.y1 - w.y0) * scale, (w.x0 + share * (w.x1 - w.x0)) * scale
        crop = gray[max(0, round(w.y0 * scale)):round(w.y1 * scale), max(0, round(x - 0.9 * h)):round(x + 0.9 * h)]
        if crop.size == 0 or np.ptp(crop) < 60:
            return True
        level, _ = cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        widest = run = 0
        for ink in (crop < level).any(axis=0):
            run = 0 if ink else run + 1
            widest = max(widest, run)
        return widest >= 0.15 * h
    return space_in


def _split_glued(w, space_in=None):
    """Separates words where Tesseract has overlooked the space:
    "Auflösung29.152,61", "3139Baustelle" (word + number) and "GebäudeGutschrift" (two German words). space_in: does the image show it (_space_in)?"""
    if w.rot != 0 or lexicon.is_valid(w.text):
        return [w]
    t = w.text
    parts = None
    m = _GLUE_WORD_NUM.match(t) or _GLUE_NUM_WORD.match(t)
    if m:
        a, b = m.group(1), m.group(2)
        word = a if a[0].isalpha() else b
        if lexicon.is_german(word):
            parts = [a, b]
    else:
        for i in range(4, len(t) - 3):
            if t[i].isupper() and t[i - 1].islower():
                a, b = t[:i], t[i:]
                if lexicon.is_german(a) and lexicon.is_german(b) and len(lexicon.core_of(b)) >= 4 and (space_in is None or space_in(w, i / len(t))):
                    parts = [a, b]
                break
    if not parts:
        return [w]
    width = w.x1 - w.x0
    x = w.x0
    out = []
    for k, p in enumerate(parts):          # width in proportion to the number of characters (gap for the space)
        pw = width * len(p) / (len(t) + 0.5)
        x0 = x if k == 0 else w.x1 - pw
        out.append(Word(p, w.conf, x0, w.y0, x0 + pw, w.y1, w.rot, w.var, w.line, w.lbox, w.order, w.support))
        x = x0 + pw
    return out


_DE_AMOUNT = re.compile(r"^[+-]?\d{1,3}(\.\d{3})*,\d{2}$")
_EN_AMOUNT = re.compile(r"^[+-]?\d{1,3}(,\d{3})*\.\d{2}$")
_BAD_AMOUNT = re.compile(r"^([+-]?\d{1,3}(?:\.\d{3})+)\.(\d{2})$")


def _fix_decimal_points(words):
    """"22.984.13" is not valid in any number format. If the page otherwise uses German amounts
    ("1.234,56"), the last separator was a comma read as a point."""
    cores = [lexicon.core_of(w.text) for w in words]
    de = sum(1 for c in cores if _DE_AMOUNT.match(c))
    en = sum(1 for c in cores if _EN_AMOUNT.match(c) and "," in c)
    if de < 2 or de <= 2 * en:
        return
    for w, c in zip(words, cores):
        m = _BAD_AMOUNT.match(c)
        if m:
            w.text = w.text.replace(c, f"{m.group(1)},{m.group(2)}")


_NUMBER = re.compile(r"([(\[]?)(\d[\d.,]*\d)([.,;:]?[)\]]?[.,;:]?)")


def _separators(crop, digits, before, after):
    """Commas and points in the image of a number (grey, dark on light): small blobs between two digits, down at the line. digits: how many it has,
    before and after: brackets around it. -> ({after so many digits: how far the blob reaches below the line, in digit heights}, is there also one
    behind the last digit?) or None if the image does not show the number clearly: digits that touch, specks, lines"""
    if crop.shape[0] < 8 or crop.shape[1] < 8 or np.ptp(crop) < 60:
        return None
    _, black = cv2.threshold(crop, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    tall, wide = crop.shape
    blobs = [b for b in cv2.connectedComponentsWithStats(black, connectivity=8)[2][1:].tolist()       # [x, y, width, height, area], without table lines
             if not (b[2] > 0.6 * wide and b[2] > 4 * b[3] or b[3] > 0.9 * tall and b[3] > 4 * b[2] and (b[0] < 2 or b[0] + b[2] > wide - 2))]
    height = max((b[3] for b in blobs), default=0)
    large = sorted(b for b in blobs if b[3] >= 0.62 * height)
    if height < 8 or len(large) != before + digits + after or any(b[2] > 1.1 * height for b in large):
        return None
    large = large[before:before + digits]
    line, top = sorted(b[1] + b[3] for b in large)[digits // 2], min(b[1] for b in large)      # lower and upper edge of the digits
    found, behind = {}, False
    for x, y, w, h, area in blobs:
        if h >= 0.62 * height or area < 3 or y + h <= top or y >= line + 0.3 * height:      # (above and below: what is left of a table line)
            continue
        at = sum(b[0] + b[2] / 2 < x + w / 2 for b in large)
        below = (y + h - line) / height
        if y < line - 0.33 * height or not -0.12 <= below <= 0.45 or w > 0.42 * height or area < 0.011 * height ** 2:
            return None                                                      # a speck, an accent, a colon
        if at == digits:
            behind = True
        elif at == 0 or at in found or x < large[at - 1][0] + large[at - 1][2] - 0.12 * height or x + w > large[at][0] + 0.12 * height:
            return None
        else:
            found[at] = below
    return found, behind


def restore_separators(words, gray, scale):
    """Tesseract sometimes leaves out the comma or point of a number, mostly in tables ("8,66" -> "866"): measure in the image whether there is one.
    Whether it is a comma or a point: by its tail, in case of doubt what the other numbers of the page use."""
    numbers = [(w, m) for w in words if w.rot == 0 and (m := _NUMBER.fullmatch(w.text))]
    used = collections.Counter(c for _, m in numbers for c in m[2] if c in ",.")
    usual = next((c for c, k in used.most_common(1) if k >= 3 and k >= 0.8 * sum(used.values())), None)
    for w, m in numbers:
        digits, h = re.sub(r"\D", "", m[2]), w.y1 - w.y0
        y0, y1, x0, x1 = (max(0, round(v * scale)) for v in (w.y0 - 0.1 * h, w.y1 + 0.25 * h, w.x0, w.x1))
        seen = _separators(gray[y0:y1, max(0, x0 - 1):x1 + 1], len(digits), len(m[1]), sum(c in ")]" for c in m[3]))
        if not seen or not seen[0]:
            continue
        read, k = {}, 0
        for c in m[2]:
            if c.isdigit():
                k += 1
            else:
                read[k] = c
        if len(seen[0]) <= len(read) or not read.keys() <= seen[0].keys():
            continue
        marks = {k: read.get(k) or ("," if below >= 0.2 or below > 0.05 and (usual or ("," if below >= 0.11 else ".")) == "," else ".")
                 for k, below in seen[0].items()}
        end = m[3]
        if end[:1] in (",", ".") and not seen[1]:                             # "275," for "2,75": it was only in the wrong place
            end = end[1:]
        w.text = m[1] + "".join(d + marks.get(i, "") for i, d in enumerate(digits, 1)) + end


# --------------------------------------------------------------------------------------------
# Page
# --------------------------------------------------------------------------------------------

@dataclass
class PageImage:
    rgb: np.ndarray        # colour image of the page (unrotated)
    scale: float           # pixels per pt
    mask: list             # rectangles (pt) with real text
    rotation: int = 0      # /Rotate of the page: it is read in display orientation
    images: list = field(default_factory=list)    # large images: (rectangle in pt, stretch pixel height/width)
    fraktur: list = field(default_factory=list)   # set by ocr_page: regions read with the Fraktur model
    fraktur_mode: str = "auto"   # second reading for Fraktur: "auto" (script detection), "always" (check every page), "off"
    same_pages: object = None        # SamePages of the document: read pages that look the same only once
    template: object = None        # accuracy "Best": image of the slide template for cropping (readers.slide_templates)
    short: bool = False            # accuracy "Best": PaddleOCR reads this page along, see shortened reading at STAGE1
    formulas: bool = False         # accuracy "Best": recognize formulas (PP-FormulaNet, setting "Recognize formulas")
    only_formulas: bool = False     # ... with PaddleOCR only because of that (handwriting as a vector drawing next to real text)
    vl: bool = False              # accuracy "Best": a handwriting model reads along (see _vl_insert)
    script: bool = False          # ... and one for old German handwriting where nothing else can read it (see _old_script)
    light: object = None         # accuracy "Best": reports that the main reading is finished (its memory is free)
    agreed: tuple = (0, 0, (), ())  # letter words of PaddleOCR on the page, how many of them Tesseract read the same, all of them one by one (_agreement)


# Shortened reading: landscape pages that PaddleOCR reads along only need the 400 dpi main reading and no full-page second
# reading "norm". Slides with images almost never agree (Sauvola ran on 19 of 19 slides, 500 dpi on 15), but these are the
# readings that PaddleOCR replaces there: 1707 words on 32 pages: 1591 instead of 1585 hits, 1667 instead of 1669 read, 154
# instead of 300 s of Tesseract. If PaddleOCR does not read the page after all, ocr_page_paddle catches up on the full reading.
# The second reading "small" stays: without it another 24 hits would be lost.
STAGE1 = [  # (name, dpi, Tesseract configuration, weight, preprocessing)
    ("400", MAIN_DPI, (), 1.2, None),
    ("300", ALT_DPI, (), 1.0, None),
    ("sauvola", MAIN_DPI, ("-c", "thresholding_method=2"), 1.0, None),
]
EXTRA_VARIANT = ("500", 500, (), 1.0, None)   # fourth reading only for difficult pages (variants disagree)
HARD_AGREEMENT = 0.93
DARK_PAGE = 100               # median grey value below which a page counts as dark (it is inverted)
DESKEW_MIN = 1.0              # from this slant (degrees) on, the page is turned straight before recognition
                              # (below that Tesseract reads well by itself; turning rather blurs then)
STAGE2 = {"norm", "vertical", "small", "dark", "ink"}   # variants of the second reading (stage 2)
CROP_SPREAD = 5               # crops in stage 2 are distributed in turn to groups of this size (large and small mixed)
CROP_BATCH = 20               # crops per Tesseract call (several groups): starting the program and loading the language
                              # model (~0.13 s) cost more than reading five crops (~0.01 s each)
# Time limits per page: upper limits against Tesseract runs that hang; normal pages need a fraction:
#   main reading                                  per variant STAGE1_CALL_BASE + STAGE1_CALL_PER_MP per megapixel,
#                                                 all together STAGE1_DEADLINE: if one variant hangs, it ends
#                                                 after its limit and the others carry on; if all hang, the page
#                                                 stays without text (warning in the log)
#   additional readings (orientation, second      STAGE2_PAGE_DEADLINE (regular), with STAGE2_TIMEOUT per
#   reading, crops, second reading of numbers)    call and STAGE2_DEADLINE per batch
#   repeating the main reading if the page        extended deadline: twice the duration of the first main reading +
#   turned out to be rotated                      ROTATION_RETRY_MIN, at least until the regular deadline of the
#                                                 additional readings, at most STAGE1_DEADLINE (large plans need as
#                                                 long for the repetition as for the first reading)
STAGE1_DEADLINE = 600         # s for the main reading of a page in total
STAGE1_CALL_BASE, STAGE1_CALL_PER_MP = 60, 5   # time limit per main reading (one variant): 60 s + 5 s per megapixel;
                              # measured at most 1 s/MP (A0 poster full of text, 80 MP: 75 s; dense A4: 5 s), so more than
                              # five times the reserve; this way a variant that hangs ends without holding up the others
STAGE2_TIMEOUT = 30           # s per call of the second reading: with image noise, psm 11 can otherwise search for minutes
STAGE2_DEADLINE = 60          # s for a batch of the second reading in total (including divided repetitions)
ROTATION_RETRY_MIN = 30       # s that the repetition on the rotated image gets at least
STAGE2_PAGE_DEADLINE = 120    # s for all additional readings of a page together; what has not been read by then
                              # keeps the main reading
# The full-page second reading (psm 11) is skipped if only image noise is left after covering (_only_noise): Otsu threshold
# of the image with its background removed (this is how Tesseract binarizes too) from NOISE_THRESHOLD on, with at least NOISE_INK
# of the page being "ink". Otsu only chooses such a threshold if there is hardly anything really dark left (just 1 % of dark
# pixels pull it to the middle); then almost white noise counts as text, and Tesseract searches thousands of spots for words:
# measured 5–50 s per page instead of less than 1 s, and whether that finished before STAGE2_TIMEOUT depended on
# the load. On the affected pages of the test documents: the same number of hits, 5 wrong words fewer.
NOISE_THRESHOLD = 245
NOISE_INK = 0.05
LIGHT_BACKGROUND = 185            # the dark class of the binarization is this light (mean) if it is not text (_light_background)
# Read regions again deliberately (_reread_regions): Fraktur pages with the Fraktur model, stretched images unwarped
FRAKTUR_CHECK_SHARE = 0.7    # images of whose text less than this share has been read with confidence and valid are also tried
FRAKTUR_CHECK_CHARS = 40    # with the Fraktur model by "auto" if at least this many characters were read in them
FRAKTUR_CONFIDENCE = 1.0       # script confidence of the Tesseract OSD from which on a page counts as Fraktur (measured: Fraktur
                              # slides 1.5–12.7; no other page of the test data was reported as Fraktur at all)
IMAGE_SHARE = 0.03            # images from this share of the page area on are regions of their own
STRETCHED = 1.15              # from this ratio of height to width of a pixel on (or the other way round) an image counts
                              # as stretched, such as a book scan inserted into a slide with distortion
FRAKTUR_VAR, UNWARPED_VAR = 40, 41   # variants of the words read this way


def _cap(dpi, shape, scale):
    """Limits the number of pixels of very large pages."""
    mp = shape[0] * shape[1] * (dpi / 72 / scale) ** 2 / 1e6
    return dpi * min(1.0, (MAX_MPIXELS / mp) ** 0.5) if mp > 0 else dpi


_ROTATE = {90: cv2.ROTATE_90_COUNTERCLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_CLOCKWISE}


AGREEMENT = 0.97   # if the 400 and 300 dpi readings agree this much, the Sauvola variant is skipped


def run_stage1(gray, scale, pool, threads, img_rot, weights, fast=False, deadline=None, report=None, short=False):
    """Main variants with voting. First 400 + 300 dpi; the Sauvola variant is only added if they do not largely
    agree (saves a third of the computing time on clean pages).
    deadline: time by which the variants have to be finished (after that OcrTimeout for the variant).
    report: progress of the page (PageProgress.report), part "s1". short: only 400 dpi (shortened reading, see STAGE1).
    -> (all raw words, words after voting)"""
    # fast mode: language model with integer weights (made from the same model, ~30 % faster)
    lang = FAST_LANG if fast else LANG
    try:
        words = _stage1_variants(gray, scale, pool, threads, img_rot, (0,) if short else (0, 1), lang, deadline, report,
                                 (0.0, 0.6))
    except OcrOutOfMemory:
        raise
    except OcrError:
        if not short:
            raise
        short = False                                   # the only reading has failed: the next one carries on
        words = _stage1_variants(gray, scale, pool, threads, img_rot, (1,), lang, deadline, report, (0.0, 0.6))
    voted = vote(words, weights)
    total = sum(len(w.text) for w in voted)
    agreed = sum(len(w.text) for w in voted if w.support >= 2)
    if fast or (total and (short or agreed >= AGREEMENT * total)):
        return words, voted
    try:
        words += _stage1_variants(gray, scale, pool, threads, img_rot, (2,), LANG, deadline, report, (0.6, 0.85))
    except OcrError:
        return words, voted                            # deadline passed or crash: the first variants carry on
    voted = vote(words, weights)
    if EXTRA_VARIANT is not None:
        total = sum(len(w.text) for w in voted)
        agreed = sum(len(w.text) for w in voted if w.support >= 2)
        if total and agreed < HARD_AGREEMENT * total:       # difficult page: one more reading
            try:
                words += _stage1_variants(gray, scale, pool, threads, img_rot, (3,), LANG, deadline, report,
                                          (0.85, 1.0))
            except OcrError:
                return words, voted
            voted = vote(words, weights)
    return words, voted


def _stage1_variants(gray, scale, pool, threads, img_rot, which, lang=LANG, deadline=None, report=None,
                     span=(0.0, 1.0)):
    jobs = []
    variants = STAGE1 + ([EXTRA_VARIANT] if EXTRA_VARIANT else [])
    for v, (name, dpi, cfg, wgt, pre) in enumerate(variants):
        if v not in which:
            continue
        dpi = _cap(dpi, gray.shape, scale)
        f = dpi / 72 / scale
        img = resize_to(gray, f)
        if pre:
            img = pre(img)
        if img_rot:
            img = cv2.rotate(img, _ROTATE[img_rot])
        limit = STAGE1_CALL_BASE + STAGE1_CALL_PER_MP * img.size / 1e6   # own limit per variant (size)
        jobs.append(pool.submit(_ocr_words_by, deadline, limit, img, scale * f, img_rot, v, 3, cfg, threads, (0, 0),
                                lang))
    words, errors = [], []
    for k, j in enumerate(jobs, 1):
        try:
            words.extend(j.result())
        except OcrError as e:          # a single variant may fail, the others carry on
            errors.append(e)
        if report:
            report("s1", span[0] + (span[1] - span[0]) * k / len(jobs),
                   T("First pass: {k} of {n} readings done", k=k, n=len(jobs)) if span[0] == 0 else T("additional reading"))
    if jobs and len(errors) == len(jobs):
        msg = T("Tesseract failed: {error}", error=errors[0])
        if any(isinstance(e, OcrOutOfMemory) for e in errors):
            raise OcrOutOfMemory(msg)
        raise OcrTimeout(msg) if all(isinstance(e, OcrTimeout) for e in errors) else OcrError(msg)
    return words


def quality(words):
    """Amount of text recognized with confidence (characters in certain, valid words)."""
    return sum(len(w.text) for w in words if w.conf >= CONFIDENT and lexicon.is_valid(w.text))


def suspicious(words):
    """Does the result suggest a page with the wrong orientation?"""
    total = sum(len(w.text) for w in words)
    if total < 40:
        return total > 0
    vertical = sum(len(w.text) for w in words if w.rot != 0)
    q = quality(words)
    return q < 0.6 * total or (vertical > 0.3 * total and q < 0.9 * total)


def maybe_blackletter(words):
    """Is the page perhaps printed in blackletter although it has been read quite well? The model for today's print reads the long s as f ("Geift", "wiffen"): some
    unknown words with an f are enough for a look by the script detection. It is reliable: no false alarm on 230 pages, real blackletter with a confidence of 12 to 35."""
    unknown = {lexicon.core_of(w.text) for w in words if "f" in w.text[:-1] and not lexicon.is_valid(w.text)}
    return len(unknown) >= max(BLACKLETTER_WORDS, BLACKLETTER_SHARE * len(words))


BLACKLETTER_WORDS, BLACKLETTER_SHARE = 4, 0.02    # so many different ones on the page, and this share of its words
ORIENTATION_SAMPLES = 3               # samples for the rotation of a scan (_reading_rotation)
ORIENTATION_DPI = 300                # (150 dpi is not enough for fine print: the detection then stays uncertain)
ORIENTATION_MAX_PT2 = 2.1e6          # larger pages (above A2) are not checked: the image would be too large, _ocr_upright catches single ones
ORIENTATION_READING = 1               # trial reading of the orientation (_orientation_by_reading): one reading per rotation with this variant from STAGE1
ORIENTATION_LEAD = 2.0          # the best rotation has to give this much more certain text than the second best
ORIENTATION_MIN_CHARS = 40         # and at least this many characters in certain, valid words


def detect_orientation(gray, scale, threads, deadline=None, sure=False):
    """Tesseract OSD: by how many degrees (counterclockwise) does the image have to be rotated, and in which
    script is it set? -> (rotation, script, script confidence). Rotation 0 if the page lies correctly or the
    detection is uncertain (None in that case with sure=True: 0 then only means "lies correctly"); ("", 0) as the script if
    OSD reports none (or the deadline of the page has passed)."""
    unclear = None if sure else 0
    timeout = STAGE2_TIMEOUT if deadline is None else min(STAGE2_TIMEOUT, deadline - time.monotonic())
    if timeout < 1:
        return unclear, "", 0.0
    img = resize_to(gray, 300 / 72 / scale)
    try:
        with _image_source(img) as (src, data):
            code, out, err = _run([str(TESSERACT), src, "stdout", "--psm", "0", "--dpi", "300"], data, threads,
                                  timeout)
    except OcrTimeout:
        return unclear, "", 0.0
    out = out.decode("utf-8", "replace")
    s = re.search(r"Script: (\w+)", out)
    sc = re.search(r"Script confidence: ([\d.]+)", out)
    script = (s.group(1), float(sc.group(1))) if s and sc else ("", 0.0)
    r = re.search(r"Rotate: (\d+)", out)
    c = re.search(r"Orientation confidence: ([\d.]+)", out)
    if not r or not c or float(c.group(1)) < 5:
        return (unclear,) + script
    cw = int(r.group(1)) % 360          # OSD: clockwise rotation that puts the text upright
    return ((360 - cw) % 360,) + script


def _orientation_by_reading(gray, scale, threads, pool=None, upright=None, deadline=None):
    """Orientation of a scan by readability: one reading per rotation (variant ORIENTATION_READING); the rotation (counterclockwise,
    as in detect_orientation) with clearly the most certain, valid text counts, otherwise None. On forms and tables with little
    running text, orientation detection (OSD) likes to confuse 90° and 270°, but text read upside down gives hardly any valid
    words ("apjundsıseg" instead of "Basispunkte"). Only lines that are horizontal in the respective orientation count: Tesseract
    itself recognizes lines lying sideways as vertical text and reads them correctly in one of the two orientations; otherwise
    180° and 270° would be level. pool: for the readings (otherwise one of its own); upright: words of this variant if the image has already
    been read as it lies; deadline: of the page."""
    limit = STAGE2_TIMEOUT if deadline is None else min(STAGE2_TIMEOUT, deadline - time.monotonic())
    if limit < 1:
        return None
    _, dpi, cfg, _, pre = STAGE1[ORIENTATION_READING]
    f = _cap(dpi, gray.shape, scale) / 72 / scale
    img = resize_to(gray, f)
    if pre:
        img = pre(img)
    with contextlib.nullcontext(pool) if pool else ThreadPoolExecutor(4) as p:      # the readings at the same time
        jobs = {rot: p.submit(ocr_words, cv2.rotate(img, _ROTATE[rot]) if rot else img, scale * f, rot, ORIENTATION_READING, 3,
                              cfg, threads, timeout=limit) for rot in (0, 90, 180, 270) if rot or upright is None}
    amount = {} if upright is None else {0: quality([w for w in upright if w.rot % 360 == 0])}
    for rot, job in jobs.items():
        try:
            amount[rot] = quality([w for w in job.result() if (w.rot + rot) % 360 == 0])
        except OcrError:
            return None
    beste = max(amount, key=amount.get)
    second = max(q for r, q in amount.items() if r != beste)
    return beste if amount[beste] >= ORIENTATION_MIN_CHARS and amount[beste] >= ORIENTATION_LEAD * second else None


def _reading_rotation(doc, rotations, threads, log=print):
    """Rotations by which the pages are read. Copiers often save scans with a wrong /Rotate, and scans bound sideways lie on their side
    in the display: every page would first be read pointlessly, then repeated rotated, and the second reading would continue on the
    image lying on its side (it reads vertical regions in both directions, which would add upside-down words). Up to
    ORIENTATION_SAMPLES samples from the pages without real text (on the others /Rotate is right). If the orientation detection (OSD) is
    uncertain, as on forms and tables with little running text, a trial reading in all four orientations decides (_orientation_by_reading; a
    certain report counts without it: it would not have decided any of the checked ones differently but costs about 10 s per sample on large
    book pages). If at least two samples agree and none contradicts (a page that is certainly upright contradicts too, an uncertain
    one does not), the rotation applies to all these pages; for a single such page only after the trial reading. A single wrong
    page among many is caught by _ocr_upright, in the same two steps."""
    scans = [i for i, p in readers.good_pages(doc) if p.rect.get_area() <= ORIENTATION_MAX_PT2 and not p.get_text("words")]
    n = len(scans)
    if not n:
        return rotations
    samples = [scans[(2 * k + 1) * n // (2 * ORIENTATION_SAMPLES)] for k in range(ORIENTATION_SAMPLES)] if n >= ORIENTATION_SAMPLES else scans
    turns, read_blocks = collections.Counter(), set()

    def turn_of(gray):
        """-> (rotation or None, has the trial reading decided?)"""
        d = detect_orientation(gray, ORIENTATION_DPI / 72, threads, sure=True)[0]
        if d is None and has_ink(gray):
            return _orientation_by_reading(gray, ORIENTATION_DPI / 72, threads), True
        return d, False
    images = [doc[i].get_pixmap(dpi=ORIENTATION_DPI, colorspace=pymupdf.csGRAY, alpha=False) for i in samples]        # (PyMuPDF: only in this thread)
    with ThreadPoolExecutor(len(samples)) as pool:
        for d, by_reading in pool.map(turn_of, [np.frombuffer(p.samples, np.uint8).reshape(p.height, p.stride)[:, :p.width] for p in images]):
            turns[d] += 1
            if by_reading:
                read_blocks.add(d)
    found = [(d, k) for d, k in turns.items() if d is not None]
    if len(found) != 1 or not found[0][0]:
        return rotations
    turn, k = found[0]
    if k < 2 and not (len(samples) == 1 and turn in read_blocks):
        return rotations
    log("  " + T("Note: The rotation stored for the scanned pages does not match the text, reading them rotated by {degrees}°.", degrees=turn) + "\n")
    aus_scans = set(scans)
    return [(r - turn) % 360 if i in aus_scans else r for i, r in enumerate(rotations)]


def _rotate_pts(pts, img_rot, w, h):
    """Points of the unrotated image (size w x h) -> points after a rotation by img_rot counterclockwise
    (inverse of _to_page)."""
    if img_rot == 90:
        return [(y, w - x) for x, y in pts]
    if img_rot == 270:
        return [(h - y, x) for x, y in pts]
    if img_rot == 180:
        return [(w - x, h - y) for x, y in pts]
    return pts


def _bbox(pts):
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def ocr_page(pimg, pool, threads=1, fast=False, report=None):
    """Recognizes all words of a page. pool: executor for Tesseract calls. report: progress report
    (PageProgress.report for this page) or None.
    Pages with a rotation (/Rotate) are read the way they are displayed, because Tesseract recognizes upright
    text much better than text lying on its side; pages scanned at an angle are turned straight before.
    The coordinates are converted back afterwards."""
    gray = to_gray(pimg.rgb, pimg.scale)
    # Mostly dark page (light text on a dark background, such as slides in a dark design): invert it. Tesseract
    # reads dark text on a light background more reliably, and all variants (not just the second reading of dark
    # areas) then work as on a normal page. Before covering real text, so that white is used on a light
    # background there too (otherwise dark boxes would result).
    if np.median(gray[::4, ::4]) < DARK_PAGE:
        gray = 255 - gray
        bg = float(np.median(gray[::4, ::4]))         # stretch the background to white: white borders around crops
        if bg > 0:                                     # should not look like a frame ("−1" would become "1")
            gray = cv2.convertScaleAbs(gray, alpha=255.0 / bg)
    if pimg.mask:
        whiten(gray, pimg.mask, pimg.scale)
    if not has_ink(gray):                              # only real text: straightening and lines are skipped
        return [], {}
    img_rot = {90: 270, 180: 180, 270: 90}.get(pimg.rotation % 360, 0)   # display = counterclockwise
    mask = pimg.mask
    if img_rot:
        h0, w0 = gray.shape[0] / pimg.scale, gray.shape[1] / pimg.scale   # unrotated, in pt
        mask = [_bbox(_rotate_pts([(r[0], r[1]), (r[2], r[3])], img_rot, w0, h0)) for r in pimg.mask]
        gray = cv2.rotate(gray, _ROTATE[img_rot])

    def read_it():
        return _ocr_gray(pimg, gray, mask, img_rot, pool, threads, fast, report)
    if pimg.same_pages is None:
        words, weights, pimg.fraktur = read_it()
    else:
        # Everything the result depends on: the image after covering, its orientation and what else the reading uses
        key = (hashlib.blake2b(gray, digest_size=16).digest(), gray.shape, pimg.scale, img_rot, fast, pimg.short,
               pimg.fraktur_mode, tuple(pimg.images), _mask_size(mask))
        words, weights, pimg.fraktur = pimg.same_pages.read(key, read_it, None if img_rot else SamePages.picture(gray, mask, pimg.scale))
    return words, weights


def _ocr_gray(pimg, gray, mask, img_rot, pool, threads, fast, report):
    """Main part of ocr_page: gray is the page image put upright with real text covered, mask its
    rectangles in this orientation. -> (words in unrotated page coordinates, weights, Fraktur regions)"""
    # Correct the slant before removing lines (slanted lines would not be recognized as lines otherwise)
    scale = pimg.scale
    shown_h, shown_w = gray.shape[0] / scale, gray.shape[1] / scale     # display in pt (before straightening)
    angle = estimate_skew(gray, scale)
    back = None
    if abs(angle) >= DESKEW_MIN:
        # Turn in recognition resolution; in scans with a low resolution, turning would otherwise blur small
        # type even more
        h, w = gray.shape[:2]
        # extend the target area by the turned corners, otherwise text in the corners of the page is missing
        a = np.radians(abs(angle))
        cw, ch = w * np.cos(a) + h * np.sin(a), w * np.sin(a) + h * np.cos(a)
        f = max(1.0, _cap(MAIN_DPI, gray.shape, scale) / 72 / scale)
        f = min(f, (RENDER_MPIXELS * 1e6 / (cw * ch)) ** 0.5)       # large format: keep the memory limit
        W, H = int(np.ceil(cw * f)), int(np.ceil(ch * f))
        turn = cv2.getRotationMatrix2D((w / 2, h / 2), angle, f)     # turn and enlarge in one step
        turn[:, 2] += (W / 2 - w / 2, H / 2 - h / 2)
        gray = cv2.warpAffine(gray, turn, (W, H), flags=cv2.INTER_CUBIC, borderValue=255)
        back = cv2.invertAffineTransform(turn)          # recognition pixels -> original pixels
        back_scale = scale                              # (converted back in pixels of the original)
        scale *= f
    gray = remove_lines(despeckle(gray, scale), scale)
    if not has_ink(gray):
        return [], {}, []
    if _light_background(gray):
        gray = normalize_background(gray)
    # Images as regions of their own only if their position is valid in page coordinates (page neither rotated nor
    # straightened); otherwise the second reading for Fraktur reads the whole page
    images = pimg.images if not img_rot and back is None else None
    fraktur = []
    words, weights = _ocr_upright(gray, scale, mask, pool, threads, fast, report, images, fraktur,
                                  pimg.fraktur_mode, pimg.short)
    whole = (0, 0, pimg.rgb.shape[1] / pimg.scale, pimg.rgb.shape[0] / pimg.scale)   # unrotated page in pt
    fraktur = fraktur if images is not None else [whole] if fraktur else []
    if back is not None:                               # back to the slanted position of the scan
        for w in words:
            w.x0, w.y0, w.x1, w.y1 = _affine_box((w.x0, w.y0, w.x1, w.y1), back, scale, back_scale)
            if w.lbox:
                w.lbox = _affine_box(w.lbox, back, scale, back_scale)
    if img_rot:                                        # back to unrotated page coordinates
        hd, wd = shown_h, shown_w
        for w in words:
            w.x0, w.y0, w.x1, w.y1 = _bbox(_to_page([(w.x0, w.y0), (w.x1, w.y1)], img_rot, wd, hd))
            w.rot = (w.rot - img_rot) % 360
            if w.lbox:
                w.lbox = _bbox(_to_page([(w.lbox[0], w.lbox[1]), (w.lbox[2], w.lbox[3])], img_rot, wd, hd))
    return words, weights, fraktur


class SamePages:
    """Results of the pages of a document that look the same after covering the real text: on slides with just text, often only
    the logo of the template is left (two sets of slides: 36 of 60 and 24 of 56 slides). Such pages are read once;
    the result only depends on the image and the values in the key. If another page is just reading the same image,
    the page waits for it (and reads by itself if that one fails).
    Pages also count as the same if this one shows nothing that the other one does not show: it may cover more with its real text, where the other one covers
    something it may have a plain colour (page numbers on a coloured bar), and right at the covered text there may be small remains (the dots of an Ä).
    The real text has to have about the same height (_mask_size)."""
    KEPT = 12                       # compared with this many pages
    TOLERANCE = 12                  # grey values, in a quarter of the resolution
    DOTS = 0.35, 0.17, 1.5          # width and height of remains as a share of the height of the text; lines may have this many pt
    HEIGHTS = 1.4                   # the typical heights of the real text differ at most by this factor

    def __init__(self):
        self.lock = threading.Lock()
        self.results = {}                           # key -> Future with (words, weights, Fraktur regions)
        self.pictures = collections.OrderedDict()   # key -> what picture() returns
        self.hits = 0

    @staticmethod
    def picture(gray, mask, scale):
        """For pages that look almost the same: (image in a quarter of the resolution, where text is covered, height of the text in pt where that is close,
        pixels of the image per pt)."""
        small, f = cv2.resize(gray, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA), scale / 4
        covered, close = np.zeros(small.shape, bool), np.zeros(small.shape, np.uint8)
        for x0, y0, x1, y1 in mask:
            for area, dx, dy, value in (covered, 1, 1, True), (close, 2, 2 + 0.3 * (y1 - y0), int(min(255, max(1, y1 - y0)))):
                part = area[max(0, int((y0 - dy) * f)):max(0, int((y1 + dy) * f) + 1), max(0, int((x0 - dx) * f)):max(0, int((x1 + dx) * f) + 1)]
                np.maximum(part, value, out=part)
        return small, covered, close, f

    def _like(self, key, picture):
        """Key of a page that shows everything this one shows, or None (to be called with self.lock)."""
        small, covered, close, f = picture
        plain = cv2.morphologyEx(small, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)) <= 2 * self.TOLERANCE
        for other, (small2, covered2, close2, _) in reversed(self.pictures.items()):
            if other[1:-1] == key[1:-1] and max(other[-1], key[-1]) <= self.HEIGHTS * min(other[-1], key[-1]) and other in self.results:
                different = (cv2.absdiff(small, small2) > self.TOLERANCE) & ~covered & ~(covered2 & plain)
                if self._only_remains(different, np.maximum(close, close2), f):
                    return other
        return None

    def _only_remains(self, different, close, f):
        """Are these places so small and so close to covered text that they can only be what sticks out of it?"""
        if (different & (close == 0)).any():
            return False
        wide, high, line = self.DOTS
        for x, y, w, h, _ in cv2.connectedComponentsWithStats(different.astype(np.uint8))[2][1:]:
            text = close[y:y + h, x:x + w].max()
            if (min(w, h) - 1) / f > line and ((h - 1) / f > high * text or (w - 1) / f > wide * text):
                return False
        return True

    def _there(self, w, picture, source):
        """Is the word that was read on the page with the picture source on the page with this picture too? Otherwise it is covered here, or it comes
        from what sticks out of the covered text there."""
        f = picture[3]
        spot = slice(max(0, int(w.y0 * f)), int(w.y1 * f) + 1), slice(max(0, int(w.x0 * f)), int(w.x1 * f) + 1)
        here, there = picture[0][spot], source[0][spot]
        if not there.size:
            return True
        dark = there < (int(there.min()) + int(there.max())) / 2
        return np.count_nonzero(cv2.absdiff(here, there) > self.TOLERANCE) <= 0.5 * min(np.count_nonzero(dark), np.count_nonzero(~dark))

    def read(self, key, read_it, picture=None):
        """Result for key; read_it() determines it if it is not there yet. picture: what picture() returns for this page, or None
        (then only exactly the same pages count). Every caller gets words of its own (inserting them into the PDF changes them)."""
        own, source = key, None
        if picture is not None:
            with self.lock:
                if key not in self.results:
                    like = self._like(key, picture)
                    if like is not None:
                        key, source = like, self.pictures[like]
                    else:
                        self.pictures[key] = picture
                        while len(self.pictures) > self.KEPT:
                            self.pictures.popitem(last=False)
        while True:
            with self.lock:
                if key not in self.results:             # (the other page has failed in the meantime)
                    key, source = own, None
                fut = self.results.get(key)
                first = fut is None
                if first:
                    fut = self.results[key] = Future()
            if first:
                try:
                    result = read_it()
                except BaseException:
                    with self.lock:
                        del self.results[key]
                    fut.set_result(None)
                    raise
                fut.set_result(result)
                break
            result = fut.result()
            if result is not None:
                with self.lock:
                    self.hits += 1
                break
            key, source = own, None
        words, weights, fraktur = result
        if source is not None:
            real = [w for w in words if any(c.isalnum() for c in w.text)]
            # (a character on its own is a stroke of the design that one page reads as "/" and the next one does not)
            words = [w for w in words if self._there(w, picture, source) and any(
                v is w or v.line == w.line and max(v.x0 - w.x1, w.x0 - v.x1, v.y0 - w.y1, w.y0 - v.y1) <= 2 * (v.y1 - v.y0) for v in real)]
        return [dataclasses.replace(w) for w in words], dict(weights), list(fraktur)


PADDLE_VAR = 30               # variant of the words that come from PaddleOCR with accuracy "Best"
FORMULA_VAR = 33               # variant of the words of a recognized formula (PP-FormulaNet, readable text)
FORMULA_TEXT_SHARE = 0.6      # this many letters in the formula region in valid words (from 4 letters on): there is text there
FORMULA_COVERAGE = 0.75         # this much of an old line in the formula region is in the formula: it gives way (see _insert_formulas)
FORMULA_COVERAGE_MIN = 0.4      # ... or this much if it is one of the lines most similar to those of the formula
FORMULA_LINE_STAYS = 5       # shorter fragments (characters) always give way
FORMULA_CHAR_WIDTH = 1.2    # without a counterpart: at most as wide per character as the characters of the old reading in the region
FORMULA_PLACE_MIN = 0.3         # the old reading has to match this much of a formula line (characters) for its words to be placed there
FORMULAS_ON_DRAWINGS = False # formula recognition also on text pages with drawn handwriting (note app over slides):
                              # mainly read nonsense there ("0,", arrows in empty space)
FORMULA_FLAT_SAME = 0.8     # a flat formula (readers.formula_flat) that repeats the old reading this much: the old one stays,
FORMULA_FLAT_FULL = 0.9       # ... if it does not lack more characters (old reading broken into digits: the formula counts)
FORMULA_NUMBER_DIGITS = 4       # numbers with this many digits ...
FORMULA_NUMBER_SAME = 0.75     # ... are written like the line reader's if its number there has this many of the same digits
_FORMULA_NUMBER = re.compile(r"(?<![\w.,])\d(?:[\d.,]*\d)?[°%]?(?![\w.,])")
FRAKTUR_WITHOUT_PADDLE = True    # accuracy "Best": no readings of PaddleOCR in Fraktur regions
FRAKTUR_TRIAL_GAIN = 1.25  # … except in images only read this way as a trial if PaddleOCR reads more than
                                # this many times as much valid text there (_fraktur_without_paddle). The only case in the development set
                                # has 2.07 times as much; the margin above 1 is caution for real Fraktur, which could not be measured
                                # for lack of material (there everything stays as before)


def ocr_page_paddle(pimg, pool, threads=1, fast=False, service=None, small=None, report=None):
    """Accuracy "Best": recognition as in ocr_page, plus PaddleOCR (readers.Readers) on the page in 200 dpi (small, rendered
    separately, because reducing the 400 dpi image would lose the finest type) with real text covered, in display
    orientation, cropped to the ink without the slide template (readers.ink_frame); both readings are merged word by word
    (readers.merge_readings).
    A page without any image content, without an answer from PaddleOCR or with an error keeps the result of ocr_page; if that
    reading was shortened (pimg.short) because PaddleOCR was to read along, the full one is made up for.
    report: progress report (parts "s1", "s2" as in ocr_page, then "p", "f", "v": waiting for and reading with the
    reader services for PaddleOCR, formulas and handwriting, see PageProgress)."""
    report = report or (lambda *a, **k: None)
    words, weights = ocr_page(pimg, pool, threads, fast, report)
    if pimg.light is not None and not pimg.short:
        # The large working images are free, and nothing is read again (that only happens after a shortened reading): while
        # this page waits for the reader services, the next one can already be read (_process_doc)
        pimg.light()

    def without_paddle():
        if not pimg.short or _aborted.is_set():         # (cancelled: do not make up for anything)
            return words, weights
        pimg.short = False
        return ocr_page(pimg, pool, threads, fast, report)
    if small is None:
        return without_paddle()
    rgb = small.rgb
    whiten(rgb, small.mask, small.scale)
    px_per_pt = small.scale
    img_rot = {90: 270, 180: 180, 270: 90}.get(pimg.rotation % 360, 0)   # as in ocr_page
    orientation = readers.text_orientation(words)                # wrong /Rotate: PaddleOCR follows the orientation of the text read
    if orientation is not None:
        img_rot = orientation
    if img_rot:
        rgb = cv2.rotate(rgb, _ROTATE[img_rot])
    landscape = rgb.shape[1] > rgb.shape[0]                 # display in landscape format: slide
    ink = has_ink(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY))
    is_worthwhile = ink and not pimg.only_formulas and readers.worthwhile(words, landscape, pimg.scale * 72)
    with_vl = ink and pimg.vl and not pimg.only_formulas
    if not is_worthwhile and not (ink and pimg.formulas) and not with_vl:
        return without_paddle()
    frame = None if img_rot else readers.ink_frame(rgb, px_per_pt, small.template)
    vl_image = rgb if with_vl or pimg.script else None  # (stays for the handwriting models, which read last; rgb is freed before)
    formulas, script, layout, on_page, doubtful = [], None, [], None, False

    def read_formulas():
        return _read_formulas(service, rgb, frame, px_per_pt, img_rot, pimg, report) if ink and pimg.formulas else []

    def finish(words, weights):                       # insert recognized formulas, then blocks of the handwriting model, which comes last:
        if script:
            return _insert_old_script(words, script, pimg), weights
        words, weights = _insert_formulas(words, weights, formulas)   # it only reads what could replace this reading
        done = [r for _, r, *_ in formulas[0]] if formulas and service.with_handwriting else []
        sure = {}
        vl = _vl_read(service, vl_image, frame, px_per_pt, img_rot, pimg, report, words, done, *layout, sure=sure, lines=on_page) if with_vl else []
        late = _old_script(service, vl_image, on_page, img_rot, px_per_pt, pimg, with_vl, report, frame, read=(vl, sure)) if doubtful else None
        if late:
            return _insert_old_script(words, late, pimg), weights
        words, weights = _vl_insert(words, weights, vl)
        passages = None
        if pimg.script and on_page:
            passages = _old_passages(service, vl_image, on_page, img_rot, px_per_pt, (vl, sure), [r for _, r, *_ in formulas[0]] if formulas else [], report)
        return (_insert_old_script(words, passages, pimg) if passages else words), weights
    if not is_worthwhile:
        formulas = read_formulas()
        return finish(*without_paddle())
    report("p", 0.0, T("waiting for PaddleOCR"))
    t_req, t_begin = time.perf_counter(), []

    def on_begin(where="cpu"):                            # (where "gpu": readers.LineServiceGPU)
        t_begin.append(time.perf_counter())
        report("p", 0.0, T("PaddleOCR is reading"), clock=True, where=where)
        TIMES.graphics = where == "gpu"
    lines = service.read(rgb[frame[1]:frame[3], frame[0]:frame[2]] if frame else rgb, on_begin=on_begin)
    t_end = time.perf_counter()
    TIMES.add("p_wait", (t_begin[0] if t_begin else t_end) - t_req)
    TIMES.add("p", t_end - (t_begin[0] if t_begin else t_end))
    if lines and (with_vl or pimg.script):
        on_page = old_script.lines_on_page(lines, frame)
    if pimg.script and lines:
        doubtful = with_vl and old_script.doubtful(on_page)
        if doubtful:                                   # the usual model reads the page first, as it would anyway (finish); a sample for the comparison would only cost time
            service.old_script_ahead(_script_memory)
        else:
            script = _old_script(service, rgb, on_page, img_rot, px_per_pt, pimg, with_vl, report, frame, layout)
    if not script:
        formulas = read_formulas()
    if lines is None:
        return finish(*without_paddle())
    report("p", 1.0, T("comparing the readings"))
    paddle = readers.paddle_words(lines, px_per_pt)
    if frame:
        paddle = readers.from_crop(paddle, frame, px_per_pt, rgb)
    if not img_rot:
        paddle = _paddle_unwarped(paddle, rgb, pimg.images, px_per_pt, service)
    del rgb, small
    if img_rot:                                        # back to unrotated page coordinates
        w_pt, h_pt = pimg.rgb.shape[1] / pimg.scale, pimg.rgb.shape[0] / pimg.scale
        shown_w, shown_h = (h_pt, w_pt) if img_rot in (90, 270) else (w_pt, h_pt)
        for p in paddle:
            r = p.rect
            p.rect = pymupdf.Rect(_bbox(_to_page([(r.x0, r.y0), (r.x1, r.y1)], img_rot, shown_w, shown_h)))
            p.rot = (p.rot - img_rot) % 360
    fraktur = _fraktur_without_paddle(pimg.fraktur, paddle, words)
    if FRAKTUR_WITHOUT_PADDLE and fraktur:               # Fraktur is read by the Fraktur model, PaddleOCR does not know it
        paddle = [p for p in paddle
                  if not any(pymupdf.Rect(r).contains((p.rect.tl + p.rect.br) / 2) for r in fraktur)]
    tess = [readers.Reading(w.text, pymupdf.Rect(w.x0, w.y0, w.x1, w.y1), "T", w.conf, w.support, word=w)
            for w in words]
    pimg.agreed = _agreement(paddle, tess)
    out, t_merge = [], time.perf_counter()
    # On slides it counts where PaddleOCR has found nothing; it does not read in Fraktur at all, document pages stay untouched
    seen = None
    if landscape and not fraktur:
        seen = pymupdf.Rect(*(v / px_per_pt for v in frame)) if frame else pymupdf.Rect(-1e6, -1e6, 1e6, 1e6)
    for k, m in enumerate(readers.merge_readings(paddle, tess, seen=seen)):
        if m.word is not None:
            out.append(m.word)
            continue
        # Reading direction and place in the reading order from the replaced word of the program (otherwise
        # reading_order puts the word next to the nearest word of the same line)
        ref = next((t.word for t in m.replaced if t.word is not None), None)
        rot = ref.rot if ref is not None and m.rot and ref.rot else m.rot
        order = ref.order + (k,) if ref is not None and ref.order is not None else None
        r = m.rect
        out.append(Word(m.text, 100 * m.score, r.x0, r.y0, r.x1, r.y1, rot, PADDLE_VAR, ("P",), None, order, 1))
    if pimg.mask:                                      # PaddleOCR also reads remains of the covering (see plausible)
        real = np.asarray(pimg.mask, float).reshape(-1, 4)
        out = [w for w in out if w.var != PADDLE_VAR or not _cover_remains(w.x0, w.y0, w.x1, w.y1, real)]
    _fix_micro(out)
    TIMES.since("merge", t_merge)
    return finish(out, weights)


def _read_formulas(service, rgb, frame, px_per_pt, img_rot, pimg, report):
    """Formula regions of the page (PaddleOCR: PP-DocLayout finds them, PP-FormulaNet reads them as LaTeX) -> (formulas
    [(lines of readable text, rectangle, score, flat)] in display coordinates (pt, rotated like the image for PaddleOCR),
    orientation)."""
    report("f", 0.0, T("waiting for formula recognition"))
    t0 = time.perf_counter()
    raw = service.formulas(rgb[frame[1]:frame[3], frame[0]:frame[2]] if frame else rgb,
                         on_begin=lambda where: report("f", 0.0, T("reading formulas"), clock=True, where=where))
    TIMES.since("formulas", t0)
    if not raw:
        return []
    ox, oy = (frame[0], frame[1]) if frame else (0, 0)
    out = []
    for latex, score, box in readers.choose_formulas(raw):
        lines = readers.formula_text(latex)
        if lines:
            out.append((lines, pymupdf.Rect((box[0] + ox) / px_per_pt, (box[1] + oy) / px_per_pt,
                                             (box[2] + ox) / px_per_pt, (box[3] + oy) / px_per_pt), score,
                        readers.formula_flat(latex)))
    w0, h0 = pimg.rgb.shape[1] / pimg.scale, pimg.rgb.shape[0] / pimg.scale       # unrotated, in pt
    return out, (img_rot, w0, h0)


_WORD = re.compile(r"(\W*)([^\W\d_]+(?:-[^\W\d_]+)*)(\W*)")          # punctuation, letters, punctuation


def _plain(t):
    """Letters only, small and without accents: "Für" and "fur" are the same word, read well and badly"""
    return "".join(c for c in unicodedata.normalize("NFKD", t.lower()) if c.isalpha())


def _words_from_line_reader(lines, old_words):
    """The line reader reads words better than the formula models. They write several without gaps, lose letters and dots, and stick them to the signs next to
    them ("kannundsolltemansicmerken!", "4(a)Homogene"). Where the old words have (almost) the same letters, their spelling and their gaps count."""
    parts = [(m.groups(), _plain(m.group(2)), lexicon.is_valid(m.group(2))) for t in old_words if (m := _WORD.fullmatch(t))]

    def like(run):
        """[(punctuation, letters, punctuation), …] of the old words that this run of letters consists of, or None"""
        plain, known = _plain(run), lexicon.is_valid(run)
        for part, letters, _ in parts:
            if letters == plain:
                return [part]
        close = [] if known else [(difflib.SequenceMatcher(None, letters, plain, autojunk=False).ratio(), n) for n, (_, letters, valid) in enumerate(parts) if valid and abs(len(letters) - len(plain)) <= 2]
        if close and max(close)[0] >= 0.85:
            return [parts[max(close, key=lambda x: (x[0], -x[1]))[1]][0]]
        # several words: cover the letters from left to right with as few errors as possible (best: errors, words so far, where from, which word)
        size = len(plain)
        best = [(0, 0, None, None)] + [(size + 1, 0, None, None)] * size
        for k in range(size):
            errors, count = best[k][:2]
            steps = [(k + 1, 1, None)] if k + 1 <= size else []
            for part, letters, valid in parts:
                n = len(letters)
                if n >= (2 if valid else 5) and plain.startswith(letters, k):
                    steps.append((k + n, 0, part))
                elif valid and n >= 4:
                    steps += [(k + m, 1, part) for m in (n - 1, n, n + 1)
                              if k + m <= size and difflib.SequenceMatcher(None, letters, plain[k:k + m], autojunk=False).ratio() >= 0.8]
            for to, cost, part in steps:
                new = errors + cost, count + 1, k, part
                if to <= size and new[:2] < best[to][:2]:
                    best[to] = new
        if size < 6 or best[size][0] > (0 if known else 0.15 * size):          # ("derVorfaktor" passes for a compound)
            return None
        found, k = [], size
        while k:
            _, _, before, part = best[k]
            found.append(part or ("", plain[before:k], ""))
            k = before
        return found[::-1] if len(found) > 1 else None

    def line(z):
        out, at = "", 0
        for m in re.finditer(r"[A-Za-zÄÖÜäöüß]{3,}", z):
            out += z[at:m.start()]
            at = m.end()
            found = None if out[-1:] in ("_", "^") or m.group() in readers.FUNCTIONS else like(m.group())
            if found is None:
                out += m.group()
                continue
            if out and not out[-1].isspace() and not found[0][0] and out[-1] not in "([{„“\"'′|‖⟨/-–":
                out += " "
            out += " ".join(p[1] for p in found)
            behind = found[-1][2]
            while behind and z[at:at + 1] == behind[0]:
                out, at, behind = out + behind[0], at + 1, behind[1:]
            if z[at:at + 1] and not z[at].isspace() and z[at] not in ")]}.,;:!?“”\"'′|‖⟩/-–_^":
                out += " "
        return " ".join((out + z[at:]).split())
    return [line(z) for z in lines]


def _left_out(word, lines):
    """Is this a real word that the formula model has left out (typed text next to a formula)?"""
    m = _WORD.fullmatch(word)
    letters, formula = _plain(m.group(2)) if m else "", _plain("".join(lines))
    if len(letters) < 4 or letters in formula or not lexicon.is_valid(m.group(2)):
        return False
    return max((difflib.SequenceMatcher(None, letters, formula[i:i + len(letters)], autojunk=False).ratio() for i in range(max(1, len(formula) - len(letters) + 1))), default=0) < 0.75


def _numbers_from_line_reader(lines, old_words):
    """The line reader reads long numbers more reliably than PP-FormulaNet (handwritten calculations: "34.690" for "34,60°",
    "0.9328" for "0,4328", with digits confused and the decimal comma as a point): if the replaced words contain a number with
    almost the same digits (FORMULA_NUMBER_SAME), its spelling counts. Short numbers stay ("√29", "5²"), except for the
    decimal point: if the line reader writes exactly this number with a comma, the comma counts ("2.16/52" for "2,16/52")."""
    def digits(x):
        return "".join(c for c in x if c.isdigit())
    numbers = [m.group() for t in old_words for m in _FORMULA_NUMBER.finditer(t)]
    stock = [x for x in numbers if len(digits(x)) >= FORMULA_NUMBER_DIGITS]
    short = [x for x in numbers if len(digits(x)) < FORMULA_NUMBER_DIGITS and "," in x]

    def swap(m):
        x = m.group()
        if len(digits(x)) < FORMULA_NUMBER_DIGITS:
            k = next((k for k, v in enumerate(short) if "." in x and v.replace(",", ".") == x), None)
            return x if k is None else short.pop(k)
        if not stock:
            return x
        choice = max(range(len(stock)), key=lambda k: difflib.SequenceMatcher(None, digits(x), digits(stock[k]),
                                                                             autojunk=False).ratio())
        if difflib.SequenceMatcher(None, digits(x), digits(stock[choice]), autojunk=False).ratio() < FORMULA_NUMBER_SAME:
            return x
        return stock.pop(choice)
    return [_FORMULA_NUMBER.sub(swap, z) for z in lines] if stock or short else lines


_SAME_FOR_PLACE = str.maketrans({"−": "-", "–": "-", "—": "-", "·": "*", "⋅": "*", "×": "*", "∗": "*", "’": "'", "′": "'",
                              "∆": "Δ"})
FORMULA_ALIGN_MIN = 4       # score of a local alignment (hit 2, error/gap -1) from which on an old line is there
FORMULA_ALIGN_CELLS = 1_500_000   # larger alignments (old characters x formula) only with difflib


def _formula_alignment(f, a, a_line):
    """Which old characters belong to which formula characters: every old line by itself is looked for in the formula as a
    connected piece (local alignment by Smith-Waterman), the best piece first; characters already taken do not match
    anything after that, and the rest of a line is looked for again. difflib used to take the longest common piece first and
    so put one that occurs several times on the wrong occurrence ("X_NP = X₁ + s_(P1 - NP) · cos (t_(P1 - NP))": s_(P1 - NP)
    on the second P1 - NP); and numerator, main line and denominator of a fraction are not in the formula in the order of
    the old lines. -> [[(formula character, old character)] per piece]"""
    if len(f) * len(a) > FORMULA_ALIGN_CELLS:
        return [[(m.a + d, m.b + d) for d in range(m.size)]
                for m in difflib.SequenceMatcher(None, f, a, autojunk=False).get_matching_blocks()]
    lines = {}
    for ai, z in enumerate(a_line):
        lines.setdefault(z, []).append(ai)
    f_free, a_free = [True] * len(f), [True] * len(a)
    m = len(f)

    def local_piece(idx):
        s = [a[i] if a_free[i] else None for i in idx]
        ff = [c if fr else "\0" for c, fr in zip(f, f_free)]
        before, back_pointers, best = [0] * (m + 1), [], (0, 0, 0)
        for i, c in enumerate(s, 1):
            now, r = [0] * (m + 1), bytearray(m + 1)
            for j in range(1, m + 1):
                d = before[j - 1] + (2 if c is not None and c == ff[j - 1] else -1)
                u, lk = before[j] - 1, now[j - 1] - 1
                if d >= u and d >= lk:
                    h, move = d, 1
                elif u >= lk:
                    h, move = u, 2
                else:
                    h, move = lk, 3
                if h > 0:
                    now[j], r[j] = h, move
                    if h > best[0]:
                        best = (h, i, j)
            back_pointers.append(r)
            before = now
        h, i, j = best
        pairs = []
        while i > 0 and j > 0 and back_pointers[i - 1][j]:
            move = back_pointers[i - 1][j]
            if move == 1:
                if s[i - 1] is not None and s[i - 1] == ff[j - 1]:
                    pairs.append((j - 1, idx[i - 1]))
                i, j = i - 1, j - 1
            elif move == 2:
                i -= 1
            else:
                j -= 1
        return h, pairs[::-1]
    stack = []
    for z, idx in lines.items():
        h, pairs = local_piece(idx)
        if h >= FORMULA_ALIGN_MIN:
            heapq.heappush(stack, (-h, z, pairs))
    out = []
    while stack:
        _, z, pairs = heapq.heappop(stack)
        if all(f_free[fi] and a_free[ai] for fi, ai in pairs):
            out.append(pairs)
            for fi, ai in pairs:
                f_free[fi] = a_free[ai] = False
        h, pairs = local_piece(lines[z])                  # taken in the meantime: anew; otherwise the rest of the line
        if h >= FORMULA_ALIGN_MIN:
            heapq.heappush(stack, (-h, z, pairs))
    return out


def _comparable(text):
    """Form for comparing the position of the formula words: NFKC (x₁ -> x1, ² -> 2), lower case, without spaces."""
    return "".join(unicodedata.normalize("NFKC", text).translate(_SAME_FOR_PLACE).lower().split())


def _formula_line_spread(tokens, r, cw=None):
    """Formula words distributed over the width of r by their number of characters, in the middle of its height (fractions and vectors
    are tall; the text layer puts the type on the lower edge, as high as the width allows: GlyphLessFont, one character =
    0.5 em), at most cw wide per character (otherwise a single "↓" would cover the whole width of the formula region) and then
    on the left. Only where the old reading matches too little of the line (_formula_places)."""
    chars_ = sum(len(w) for w in tokens) + len(tokens) - 1
    step = r.width / max(chars_, 1)
    if cw:
        step = min(step, cw)
    band = min(r.height, 2 * step)
    y0, y1 = (r.y0 + r.y1 - band) / 2, (r.y0 + r.y1 + band) / 2
    out, x = [], r.x0
    for text in tokens:
        out.append(pymupdf.Rect(x, y0, x + len(text) * step, y1))
        x += (len(text) + 1) * step
    return out


def _formula_places(lines, old_words):
    """Where each word of a formula is: PP-FormulaNet does not say, but the replaced words of the line reader do. Aligned character by
    character, a formula word lies over the old characters it matches; a word that gets nothing but occurs exactly once among the
    remaining old characters lies there (the denominator "2" of a fraction: the old reading has it as a line of its own below
    "= 370", the formula before it). Characters at the edge that do not match extend a word up to its neighbours; words without
    a counterpart (fraction bar as "/", brackets, characters read differently) lie between their neighbours, distributed in a gap
    of the same line, otherwise in the middle between them. Before, the words were distributed over the width of the formula
    region by their number of characters and were visibly off (11 of 40 spots in a sample). old_words: [(word, box, old
    line)] in reading direction, display coordinates. -> for each line [Rect per word] or None (matches less than
    FORMULA_PLACE_MIN: then _formula_line_spread)."""
    def joined_up(bs):
        return pymupdf.Rect(min(b.x0 for b in bs), min(b.y0 for b in bs), max(b.x1 for b in bs), max(b.y1 for b in bs))

    def side_by_side(a, b):                            # overlapping vertically: the same line
        return min(a.y1, b.y1) > max(a.y0, b.y0)
    a_text, a_box, a_line = [], [], []
    for w, b, z in old_words:
        n = _comparable(w.text)
        a_text.append(n)
        a_line += [z] * len(n)
        a_box += [pymupdf.Rect(b.x0 + k * b.width / len(n), b.y0, b.x0 + (k + 1) * b.width / len(n), b.y1)
                  for k in range(len(n))]
    a_text = "".join(a_text)
    tokens = [z.split() for z in lines]
    lengths = [[len(_comparable(t)) for t in ws] for ws in tokens]
    f_text, f_where = [], []
    for j, ws in enumerate(tokens):
        for k, t in enumerate(ws):
            f_text.append(_comparable(t))
            f_where += [(j, k, i) for i in range(lengths[j][k])]
    f_text = "".join(f_text)
    blocks = collections.defaultdict(lambda: collections.defaultdict(list))   # (line, word) -> block -> [(i, old)]
    if a_text and f_text:
        for nr, pairs in enumerate(_formula_alignment(f_text, a_text, a_line)):
            for fi, ai in pairs:
                j, k, i = f_where[fi]
                blocks[(j, k)][nr].append((i, ai))
    # for each word the block with most of its characters, plus characters of other blocks close to it (not further away than the
    # word is long); a single identical character far away would be coincidence
    def heap(zs):
        """The characters of a word that lie close together (the largest heap): if the line reader reads two exercises as one
        line, the local alignment jumps the gap between them ("18x)" got the x of "c) x - y", and the box
        became 200 pt wide)."""
        zs = sorted(zs, key=lambda z: a_box[z[1]].x0)
        width = sorted(a_box[a].width for _, a in zs)[len(zs) // 2]
        hs = [[zs[0]]]
        for z in zs[1:]:
            v, b = a_box[hs[-1][-1][1]], a_box[z[1]]
            if b.x0 - v.x1 > 2 * width or not side_by_side(v, b):
                hs.append([z])
            else:
                hs[-1].append(z)
        return sorted(max(hs, key=len))
    core = {}
    for (j, k), bl in blocks.items():
        zs = heap(max(bl.values(), key=len))
        b = joined_up([a_box[a] for _, a in zs])
        reach = max(0, lengths[j][k] - len(zs)) * b.width / len(zs)   # as wide as the word still lacks characters
        own = set(zs)                                     # (stay in any case: a dash can have a box without height, which overlaps nothing)
        zs = sorted(z for v in bl.values() for z in v if z in own or
                    b.x0 - reach <= (a_box[z[1]].x0 + a_box[z[1]].x1) / 2 <= b.x1 + reach and side_by_side(a_box[z[1]], b))
        core[(j, k)] = zs
    # Words without a match: if their core (letters and digits, "(1;" -> "1"; without any the whole word, "=") occurs exactly
    # once among the remaining old characters, they lie there. The line reader reads the entries of a vector line by line
    # ("1 3" above "2 4" for "(1; 2) + (3; 4)"), and single characters are too little for the local alignment
    used = {a for zs in core.values() for _, a in zs}
    for j, ws in enumerate(tokens):
        for k, t in enumerate(ws):
            n = _comparable(t)
            if (j, k) in core or not n:
                continue
            move = [i for i, c in enumerate(n) if c.isalnum()] or list(range(len(n)))
            short = "".join(n[i] for i in move)
            spots = [s for s in range(len(a_text) - len(short) + 1)
                       if a_text.startswith(short, s) and not used.intersection(range(s, s + len(short)))]
            if len(spots) == 1:
                core[(j, k)] = [(i, spots[0] + q) for q, i in enumerate(move)]
                used.update(range(spots[0], spots[0] + len(short)))
    out = []
    for j, ws in enumerate(tokens):
        anchors = [k for k in range(len(ws)) if (j, k) in core]
        matched = sum(len(core[(j, k)]) for k in anchors)
        if not sum(lengths[j]) or matched < max(2, FORMULA_PLACE_MIN * sum(lengths[j])):
            out.append(None)
            continue
        cores = {k: joined_up([a_box[a] for _, a in core[(j, k)]]) for k in anchors}
        boxes = [None] * len(ws)
        for nr, k in enumerate(anchors):                  # extend by characters at the edge that do not match, up to the neighbours
            b, zs = cores[k], core[(j, k)]
            cw = b.width / max(1, zs[-1][0] - zs[0][0] + 1)
            x0, x1 = b.x0 - zs[0][0] * cw, b.x1 + (lengths[j][k] - 1 - zs[-1][0]) * cw
            if nr and side_by_side(cores[anchors[nr - 1]], b) and cores[anchors[nr - 1]].x1 <= b.x0:
                x0 = max(x0, cores[anchors[nr - 1]].x1)
            if nr + 1 < len(anchors) and side_by_side(cores[anchors[nr + 1]], b) and cores[anchors[nr + 1]].x0 >= b.x1:
                x1 = min(x1, cores[anchors[nr + 1]].x0)
            boxes[k] = pymupdf.Rect(x0, b.y0, x1, b.y1)
        cw = sum(cores[k].width for k in anchors) / max(1, sum(len(core[(j, k)]) for k in anchors))
        height = sorted(cores[k].height for k in anchors)[len(anchors) // 2] or max(cores[k].height for k in anchors)
        if not height:                                    # nothing but dashes: that is no line to go by
            out.append(None)
            continue
        for k in anchors:
            if not boxes[k].height:                       # a dash without height is as tall as its line, otherwise it would not be written
                boxes[k] = pymupdf.Rect(boxes[k].x0, boxes[k].y0 - height / 2, boxes[k].x1, boxes[k].y0 + height / 2)
        k = 0
        while k < len(ws):
            if boxes[k] is not None:
                k += 1
                continue
            e = k
            while e < len(ws) and boxes[e] is None:
                e += 1
            before = boxes[k - 1] if k else None
            after = boxes[e] if e < len(ws) else None
            n = [max(1, lengths[j][i]) for i in range(k, e)]
            needed = (sum(n) + len(n) + 1) * cw            # with a distance of one character each
            if before is not None and after is not None and side_by_side(before, after) and after.x0 - before.x1 >= 0.5 * needed:
                x0, x1 = before.x1, after.x0                    # gap in the same line
                y0, y1 = max(before.y0, after.y0), min(before.y1, after.y1)
            else:
                if before is not None and after is not None:    # "/" between numerator and denominator, for example
                    cx = (before.x1 + after.x0) / 2
                    cy = (before.y0 + before.y1 + after.y0 + after.y1) / 4
                    x0, x1 = cx - needed / 2, cx + needed / 2
                elif before is not None:
                    cy = (before.y0 + before.y1) / 2
                    x0, x1 = before.x1, before.x1 + needed
                else:
                    cy = (after.y0 + after.y1) / 2
                    x0, x1 = after.x0 - needed, after.x0
                y0, y1 = cy - height / 2, cy + height / 2
            step = (x1 - x0) / (sum(n) + len(n) + 1)
            x = x0 + step
            for i in range(k, e):
                boxes[i] = pymupdf.Rect(x, y0, x + n[i - k] * step, y1)
                x += (n[i - k] + 1) * step
            k = e
        out.append(boxes)
    return out


# Label of an exercise at the start of a line ("c)", "2.", "(b)"): the layout detection often includes it in the formula region, but
# PP-FormulaNet rarely reads it ("c) ∫f(x)dx = 0" -> "∫₋₂² f(x) dx = 0")
_EXERCISE = re.compile(r"^\(?[a-zA-Z0-9]{1,2}[).]$")
_FORMULA_LABEL = re.compile(r"^\(?\w{1,2}[).]")    # the formula has read its label itself ("(b) |x - 1| < 3x + 2")


def _compact(text):
    """Form for comparison: digits and letters (x² -> x2), without spaces and brackets."""
    return "".join(c for c in unicodedata.normalize("NFKC", text).lower() if c.isalnum())


def _insert_formulas(words, weights, formulas):
    """Put recognized formulas in place of the words that the program and PaddleOCR have read in their region (mostly taken apart
    there: "√52+2=√23LE" instead of "√(5² + 2²) = √29"), line by line: if PP-FormulaNet reads fewer lines from a region with
    several lines than the program found there (the layout detection sometimes combines exercises a) b) c)), each formula line only
    replaces the old line it resembles most; the others stay. If there is text in the region (the letters read are mostly
    in valid words), the layout detection has taken text for a formula, and the reading stays. A flat formula (without
    fraction, root, superscript/subscript …) only replaces the old reading if that says something else (FORMULA_FLAT_SAME)
    or has lost characters (FORMULA_FLAT_FULL; "360 5 7 2 1" for "R = 570 - 210 = 360"): the line reader reads such lines
    just as well otherwise, and the digits of handwritten calculations mostly more reliably ("5823900 Meter" instead of
    "5823900Mter")."""
    if not formulas or not formulas[0]:
        return words, weights
    formulas, (img_rot, w0, h0) = formulas
    shown_w, shown_h = (h0, w0) if img_rot in (90, 270) else (w0, h0)

    def to_display(w):                                        # word -> box in display coordinates
        return pymupdf.Rect(_bbox(_rotate_pts([(w.x0, w.y0), (w.x1, w.y1)], img_rot, w0, h0))) if img_rot else \
            pymupdf.Rect(w.x0, w.y0, w.x1, w.y1)

    def to_page(r):
        return _bbox(_to_page([(r[0], r[1]), (r[2], r[3])], img_rot, shown_w, shown_h)) if img_rot else tuple(r)
    rot = (-img_rot) % 360
    out = list(words)
    for i, (lines, rect, score, flat) in enumerate(formulas):
        inside = [(w, to_display(w)) for w in out]
        inside = [(w, b) for w, b in inside if rect.contains((b.tl + b.br) / 2)]
        letters = sum(sum(c.isalpha() for c in w.text) for w, _ in inside)
        valid = sum(sum(c.isalpha() for c in w.text) for w, _ in inside
                      if len(lexicon.core_of(w.text)) >= 4 and lexicon.is_valid(w.text))
        if letters >= 12 and valid >= FORMULA_TEXT_SHARE * letters:
            continue
        # old lines in the region (by their middle in display coordinates)
        old_lines = []
        height = sorted(b.height for _, b in inside)[len(inside) // 2] if inside else 0
        for w, b in sorted(inside, key=lambda x: (x[1].y0 + x[1].y1) / 2):
            m = (b.y0 + b.y1) / 2
            if old_lines and abs(m - old_lines[-1][0]) <= 0.5 * height:
                old_lines[-1][1].append((w, b))
            else:
                old_lines.append([m, [(w, b)]])
        # Which old lines give way? Short fragments (below FORMULA_LINE_STAYS characters) always, because the program also reads numerator and
        # denominator of a fraction or the entries of a vector as lines of their own; longer ones if their content is clearly in the
        # formula (FORMULA_COVERAGE) or if they are among those most similar to it (as many as the formula has lines, at least
        # FORMULA_COVERAGE_MIN). The others stay: the layout detection sometimes combines exercises a) b) c) in one region
        # of which PP-FormulaNet only reads one.
        formula = _compact(" ".join(lines))
        if flat and inside:
            old = "".join(_compact(" ".join(w.text for w, _ in sorted(ws, key=lambda x: x[1].x0))) for _, ws in old_lines)
            if len(old) >= FORMULA_FLAT_FULL * len(formula) and \
                    difflib.SequenceMatcher(None, old, formula, autojunk=False).ratio() >= FORMULA_FLAT_SAME:
                continue
        replaced, sized, labels = [], [], set()
        formula_places = _comparable(" ".join(lines))
        own_label = bool(lines) and _FORMULA_LABEL.match(lines[0].strip())
        for _, ws in old_lines:
            ws = sorted(ws, key=lambda x: x[1].x0)
            k = _compact(" ".join(w.text for w, _ in ws))   # including the label: "a) -2x+1 < -3" is not a fragment
            if len(ws) > 1 and not own_label and _EXERCISE.match(ws[0][0].text) and \
                    _comparable(ws[0][0].text) not in formula_places:
                labels.add(id(ws[0][0]))                # stays
                ws = ws[1:]
            if len(k) < FORMULA_LINE_STAYS:
                replaced += ws
                continue
            d = sum(m.size for m in difflib.SequenceMatcher(None, k, formula, autojunk=False).get_matching_blocks()) / len(k)
            sized.append((d, ws))
        sized.sort(key=lambda x: -x[0])
        for rang, (d, ws) in enumerate(sized):
            if d >= FORMULA_COVERAGE or (rang < len(lines) and d >= FORMULA_COVERAGE_MIN):
                replaced += ws
        if inside and not replaced:
            continue                                    # none of this is this formula: the old reading stays
        replaced_texts = [w.text for w, _ in replaced]
        lines = _words_from_line_reader(_numbers_from_line_reader(lines, replaced_texts), replaced_texts)
        left_out = {id(w) for w, _ in replaced if _left_out(w.text, lines)}         # stay like the labels
        labels |= left_out
        replaced = [x for x in replaced if id(x[0]) not in left_out]
        if left_out and not replaced:
            continue                                    # only text here, and the formula says something else
        # Position: the formula region of the layout detection (more exact than the old reading), without the height of lines that
        # stay; the formula lies between the nearest one that stays above and the one below
        area_rect = pymupdf.Rect(rect)
        if replaced and len(replaced) + len(labels) < len(inside):
            gone_ids = {id(w) for w, _ in replaced}
            middle = sum((bx.y0 + bx.y1) / 2 for _, bx in replaced) / len(replaced)
            for w, bx in inside:
                if id(w) in gone_ids or id(w) in labels:
                    continue
                if bx.y1 <= middle:
                    area_rect.y0 = max(area_rect.y0, bx.y1)
                elif bx.y0 >= middle:
                    area_rect.y1 = min(area_rect.y1, bx.y0)
            if area_rect.height < 0.2 * rect.height:          # (lines that stay overlap: then the whole region)
                area_rect = pymupdf.Rect(rect)
        h = area_rect.height / len(lines)
        targets = [(z, pymupdf.Rect(area_rect.x0, area_rect.y0 + k * h, area_rect.x1, area_rect.y0 + (k + 1) * h), [])
                 for k, z in enumerate(lines)]
        if targets:
            targets[0] = (targets[0][0], targets[0][1], [w for w, _ in replaced])
        if not targets:
            continue
        order = min((w.order for w, _ in inside if w.order is not None), default=None)
        gone = {id(w) for _, _, ws in targets for w in ws}
        out = [w for w in out if id(w) not in gone]
        old_words = [(w, b, zi) for zi, (_, ws) in enumerate(old_lines) for w, b in sorted(ws, key=lambda x: x[1].x0)
                if id(w) in gone]
        places = _formula_places([z for z, _, _ in targets], old_words)
        widths = sorted(b.width / len(n) for w, b in inside if (n := _comparable(w.text)))
        cw = FORMULA_CHAR_WIDTH * widths[len(widths) // 2] if widths else None
        for j, (z, r, _) in enumerate(targets):
            tokens = z.split()
            for k, (text, b) in enumerate(zip(tokens, places[j] or _formula_line_spread(tokens, r, cw))):
                if places[j]:
                    # at most as high as two characters are wide, in the middle over the old characters: the text layer sets the type as
                    # high as the word and compresses it to its width (GlyphLessFont, one character = 0.5 em), and MuPDF compresses the
                    # height too, so a narrow word in the tall box of a handwritten line was at its lower edge
                    # ("|(5;" 14 of 37 pt high)
                    band = min(b.height, 2 * b.width / max(1, len(text)))
                    b = pymupdf.Rect(b.x0, (b.y0 + b.y1 - band) / 2, b.x1, (b.y0 + b.y1 + band) / 2)
                    # not beyond the formula region: extended at the edge by characters that do not match, "|b⃗|" stuck out of
                    # the page on the left
                    if b.x0 < rect.x0 or b.x1 > rect.x1:
                        wide = min(b.width, rect.width)
                        x0 = min(max(b.x0, rect.x0), rect.x1 - wide)
                        b = pymupdf.Rect(x0, b.y0, x0 + wide, b.y1)
                b = to_page((b.x0, b.y0, b.x1, b.y1))
                out.append(Word(text, 100 * score, b[0], b[1], b[2], b[3], rot, FORMULA_VAR, ("F", i, j), None,
                                order + (j, k) if order is not None else None, 1))
    return out, weights


VL_VAR = 34                   # variant of the words that a handwriting model has read
# Blocks of these kinds never replace anything: the program reads tables and text in images better (development set: tables
# 947 instead of 1244 of 1299 words, almost no text in diagrams; simulation 2026-12-07)
VL_WITHOUT = frozenset({"table", "image", "chart", "seal", "header_image", "footer_image"})
VL_LESS = 0.2              # a block replaces if it reads this much less nonsense (share of the letter words) ...
VL_LESS_MIN = 2            # ... at least this much less ...
VL_VALID_STAYS = 0.8       # ... and at least this many valid words compared with the program
VL_PAGE_RULE = True         # on pages with handwriting (_vl_read) _vl_sufficient is enough for the other blocks of text
VL_PAGE_MIN, VL_PAGE_SHARE = 3, 0.10   # page of many short blocks: this much less nonsense in total (words, share), ...
VL_PAGE_CORRECTED = 0.5        # ... and at least this much of the nonsense in their blocks of text corrected (_vl_whole_page)
VL_PRINTED, VL_PRINTED_MIN = 0.7, 3    # a block is printed if Tesseract reads at least this share of PaddleOCR's words the same (from this many on). Between 0.6 and
                              # 0.7 the model read better in all of 5 development sets, neat handwriting as well as bad print, and there were 7 such blocks on 89 printed pages
VL_ALL_PRINTED = (8, 0.9)            # ... and on a page with handwriting only from this many words and this share on
TABLE_AGREED, TABLE_MIN = 0.65, 4       # a table contains handwriting if Tesseract reads less than this share of PaddleOCR's words and numbers the same
                                         # (development tables: filled in by hand up to 0.62, printed from 0.70 on; with 0.8 the models also read badly scanned printed tables and lost words) and at least this many differently ...
TABLE_FIXED = 0.5                       # ... from this share on (a form with printed labels) whatever both read the same stays
TABLE_SAME = 0.85                    # if the model reads this much the same as the program, the program's reading stays (it knows better what is where)
VL_AGREED, VL_AGREED_MIN = 0.42, 8  # handwriting is also a page on which Tesseract reads less than this share of PaddleOCR's words
VL_AGREED_MANY, VL_MANY = 0.48, 30  # (at least this many; the higher share if there are many) the same. This also notices errors that result in
                              # valid words ("hoben" instead of "haben"). Development pages with Tesseract 5.5.6: pure handwriting 0.05 to 0.42,
                              # print 0.44 to 1, with 30 words and more from 0.55 on (median 0.95).
                              # With 0.6 the regression set lost 9 of 2935 hits; per block instead of per page, print lost 10 words
VL_BY_HAND, VL_BY_HAND_MIN = 0.2, 5    # a single block is handwriting if Tesseract reads at most this share of PaddleOCR's words (at least this many) the same.
                              # Of 368 blocks on 122 printed development pages that is true of three
VL_SURE = (0.9, 0.7), (0.8, 0.5)     # a block also counts if the model is this sure of it and Tesseract and PaddleOCR read less than this share of its words the same
VL_DOUBTFUL = 8, 0.6, 0.4     # blocks that they read differently so often (words at least, share that is the same) are always read: handwriting next to print. Of 134 printed
                              # blocks of this size on development pages 7 are below that, of 63 handwritten ones 61. The second share: for text outside the layout
VL_MORE = 0.75, 2, 5, 0.25    # ... or if it is this sure, reads so many times as many valid words (and this many more), and at most this share of its words is unknown
VL_ASTRAY = 8, 0.4, 0.6       # a block does not count if the model has less than this share of the words (at least so many) that Tesseract and PaddleOCR both read there
                              # (Qwen translated an English paragraph: 0.2; right readings 0.5 to 1, mostly above 0.8). The third value: they have to agree on this share
VL_LIKE = 0.8                 # ... similar: ratio of difflib, minus a little for the distance in the block (_vl_corrected)
VL_LETTERS = True             # (see _vl_keeps)
VL_FORMULA = frozenset({"display_formula", "inline_formula"})   # formula blocks of the handwriting model (see _vl_insert)
VL_REPEATS = re.compile(r"(.{2,40}?)\1{3,}", re.S)   # the model went round in circles (2000 words on a screenshot)
VL_REPEATS_TABLE = re.compile(r"(.{2,80}?)\1{7,}", re.S)   # (in tables, numbers and empty cells repeat anyway)
# Formula notation: Greek letters, superscripts/subscripts, root, sum, accent, multiplication, comparison and
# arrow signs; such words are not nonsense, just not in the dictionary
_VL_FORMULA_CHARS = re.compile("[Ͱ-Ͽἀ-῿²³¹⁰-₟ᴬ-ᵪᶛ-ᶿ"
                               "√∛∜∑∏∫∬∮∞∂∇±∓×÷·⋅∘≤≥≠≈≡∼≃≅∝→←↔⇒⇐⇔∈∉⊂⊆⊃⊇∪∩′″^_̀-ͯ⃐-⃿]")
_VL_IDENTIFIER = re.compile(r"^[A-Za-z]{1,3}\d+(?:[-/][A-Za-z]{1,3}\d+)*$")   # "P1", "rP1-P2": identifiers, not nonsense


FORMULAS_GPU = True            # if the graphics card reads along (_vl_on), it also reads the formulas (readers.FormulaServiceGPU):
                              # the same models, a process of its own instead of waiting behind the lines in the processor's service
WAITING_PAGES = 3            # with accuracy "Best", up to so many times as many pages are in progress as are being read by Tesseract at the same time
LINES_GPU = True             # ... and the lines that PaddleOCR finds on the processor (readers.LineServiceGPU:
                              # like the processor without TF32; reading is the expensive part)


def _vl_on(service, vl=None):
    """Does a handwriting model read along? Only with accuracy "Best", with its environment installed, and if it is turned on:
    vl=True/False (switch "Recognize handwriting", --handwriting); vl=None (test tools): environment variable PDF_OCR_VL=1."""
    if vl is None:
        vl = os.environ.get("PDF_OCR_VL") == "1"
    return service is not None and bool(vl) and (readers.vl_available() or readers.hw_folder() is not None)


def _script_on(service, script=None):
    """Does a model for old German handwriting (Kurrent, Sütterlin) read along? Only with accuracy "Best", with its module installed, and if it is turned on:
    script=True/False (switch, --old-script); script=None (test tools): if the environment variable PDF_OCR_KURRENT names its folder."""
    if script is None:
        script = bool(os.environ.get("PDF_OCR_KURRENT"))
    return service is not None and bool(script) and readers.old_script_folder() is not None


def _vl_read(service, rgb, frame, px_per_pt, img_rot, pimg, report, words, done=(), known=None, sure=None, lines=None):
    """Blocks of text on the page read by the handwriting model -> ([(lines of readable text, rectangle, kind)] in display coordinates (pt,
    rotated like the image for PaddleOCR), orientation), without the kinds VL_WITHOUT and without blocks in which the model went round
    in circles.
    In steps: first only the layout of the page (less than a second), then the blocks that could replace the reading of the program
    (words: finished, with PaddleOCR and formulas) by themselves (_vl_can_replace), and only if one of them does, that is on pages with
    handwriting, the other blocks of text and formulas. _vl_insert would discard everything else anyway, and reading it would only cost
    time, over a minute per page on densely printed pages (development pages, 2026-12-15: 7 % of the characters generated were
    needed, no block at all on 41 of 55 pages). The model reads every block on its own: a block is read exactly as it is
    within the whole page (checked).
    known: layout of the page, if the model has already been asked for it (_script_sample). sure: None or a dictionary; all blocks of text of the page are
    added to it with how sure the model is of its reading (rectangle -> 0 to 1; 0: not read). lines: what PaddleOCR has found (old_script.lines_on_page), for text
    outside the blocks of the layout.
    -> ([(lines, rectangle, kind, …), …], (rotation, width, height), a page with handwriting?, {rectangles of the blocks that count anyway: _vl_trusted})"""
    where = "gpu" if readers.vl_available() else "cpu"
    report("v", 0.0, T("waiting for the graphics card") if where == "gpu" else T("waiting for the handwriting model"))
    t0 = time.perf_counter()
    lay = known if known and service.vl_knows(known[0]) else service.vl_layout(
        rgb[frame[1]:frame[3], frame[0]:frame[2]] if frame else rgb,
        on_begin=lambda: report("v", 0.0, T("looking for handwriting"), clock=True, where=where),
        on_launch=lambda: report("v", 0.0, T("starting the handwriting model"), where=where))
    if not lay:
        TIMES.since("vl", t0)
        return []
    number, layout = lay
    ox, oy = (frame[0], frame[1]) if frame else (0, 0)
    w0, h0 = pimg.rgb.shape[1] / pimg.scale, pimg.rgb.shape[0] / pimg.scale       # unrotated, in pt
    to_display = _vl_to_display(img_rot, w0, h0)

    def rectangle(box):
        return pymupdf.Rect((box[0] + ox) / px_per_pt, (box[1] + oy) / px_per_pt,
                            (box[2] + ox) / px_per_pt, (box[3] + oy) / px_per_pt)
    if sure is not None:
        sure.update({tuple(rectangle(box)): 0.0 for kind, box in layout if kind not in VL_WITHOUT and kind not in VL_FORMULA})

    language = {"english": True} if lexicon.english_page(w.text for w in words) else {}

    def astray(rect, lines):
        """Has the model written something else than what stands there (a translation, a summary)? Then the words are missing that the program has certainly read.
        Only for print: in handwriting Tesseract and PaddleOCR often make the same mistakes"""
        same_words = [yes for p, yes in single if rect.contains(p)]
        if n and sum(same_words) < VL_ASTRAY[2] * len(same_words):
            return False
        inside = _vl_in_block(words, rect, to_display)
        certain = [w for w, b in inside if any(yes and b.contains(p) for p, yes in single)] if n else [w for w, _ in inside if w.conf >= 80 and w.support > 1 and _vl_wordlike(w.text)]
        certain, there = (collections.Counter(old_script.plain(t) for t in x) for x in ([w.text for w in certain], [t for z in lines for t in z.split()]))
        return certain.total() >= VL_ASTRAY[0] and (certain & there).total() < VL_ASTRAY[1] * certain.total()

    def read(boxes, carry_on=False, table=False):
        raw = service.vl_read(number, boxes, more=carry_on, table=table, on_begin=lambda: report("v", 0.0, T("reading handwriting"), clock=True, where=where),
                              **({"sure": True} if sure is not None and not table else {}), **language)
        out = []
        for kind, box, t, *how_sure in raw or []:
            kind = "text" if box in drawn else kind
            if how_sure:
                sure[tuple(rectangle(box))] = how_sure[0]
            if kind in VL_WITHOUT and not table or not table and VL_REPEATS.search("".join(t.split())):
                continue
            lines = readers.vl_table(t) if table else readers.vl_lines(t)
            if table and VL_REPEATS_TABLE.search("".join("".join(z.split()) for z in lines)) or not table and astray(rectangle(box), lines):
                continue
            if lines and where == "cpu" and not table and kind not in VL_FORMULA:
                lines = _vl_corrected(lines, [w for w, _ in _vl_in_block(words, rectangle(box), to_display)])
            if lines:
                out.append((lines, rectangle(box), "table" if table else kind))
        return out

    def pair(lines, r):                               # (words of the program, words of the model) in a block
        return _vl_old(words, r, to_display), [t for z in lines for t in z.split()]
    # done: formulas that the same model (GLM-OCR) has already read as formulas. With the instruction for text it would only take time and read them worse
    layout = [(kind, box) for kind, box in layout if kind not in VL_FORMULA or not any(
        (rectangle(box) & r).get_area() > 0.5 * rectangle(box).get_area() for r in done)]
    old = [(kind, box, _vl_old(words, rectangle(box), to_display)) for kind, box in layout if kind not in VL_WITHOUT]
    # 1. If Tesseract and PaddleOCR almost never agree (VL_AGREED), it is handwriting: read all blocks. Otherwise the blocks that could replace
    #    by themselves (a formula block can do that too, see _vl_insert); if one does, it is a page with handwriting.
    #    GLM-OCR does not read a block on which they agree (VL_PRINTED): it is printed, and its "nonsense" is names and technical terms. Qwen on
    #    the graphics card also checks such blocks: that takes hardly any time there, and it reads print well
    n, agreed, single, numbers = pimg.agreed
    single, numbers = ([((b.tl + b.br) / 2, yes) for b, yes in ((to_display(b), yes) for b, yes in x)] for x in (single, numbers))

    def seldom(n, agreed):
        return n >= VL_AGREED_MIN and agreed < (VL_AGREED_MANY if n >= VL_MANY else VL_AGREED) * n
    # also without the words in tables: a printed table would make the notes around it pass for print (tables: see 3.)
    tables = [rectangle(box) for kind, box in layout if kind == "table"]
    outside = [yes for p, yes in single if not any(r.contains(p) for r in tables)]
    disagree = seldom(n, agreed) or seldom(len(outside), sum(outside))

    def same(box, pairs):                           # [read the same?, …] of the words in the block
        r = rectangle(box)
        return [yes for p, yes in pairs if r.contains(p)]

    def printed(box, at_least=VL_PRINTED_MIN, share=VL_PRINTED):
        # if PaddleOCR has not read the page (readers.worthwhile), the words that the program has read with confidence count
        g = same(box, single) if n else [w.conf >= 80 and w.support > 1 for w, _ in _vl_in_block(words, rectangle(box), to_display) if any(c.isalnum() for c in w.text)]
        return where == "cpu" and not disagree and len(g) >= at_least and sum(g) >= share * len(g)

    def by_hand(kind, box):
        g = same(box, single)
        return kind not in VL_FORMULA and len(g) >= VL_BY_HAND_MIN and sum(g) <= VL_BY_HAND * len(g)
    notes = [box for kind, box, _ in old if by_hand(kind, box)]                 # handwriting among print

    def doubtful(kind, box, share=VL_DOUBTFUL[1]):
        g = same(box, single)
        return kind not in VL_FORMULA and len(g) >= VL_DOUBTFUL[0] and sum(g) < share * len(g)
    # The layout model overlooks faint handwriting: text that PaddleOCR has found outside its blocks is read too if it looks like handwriting
    more = [[x0 - ox, y0 - oy, x1 - ox, y1 - oy] for x0, y0, x1, y1 in old_script.overlooked(lines or [], [(b[0] + ox, b[1] + oy, b[2] + ox, b[3] + oy) for _, b in layout])]
    more = [["text", [max(0, round(v)) for v in box]] for box in more if disagree or doubtful("text", box, VL_DOUBTFUL[2])]
    # ... or takes it for a drawing
    drawn = [box for kind, box in layout if kind in ("image", "chart") and (disagree or doubtful("text", box, VL_DOUBTFUL[2]))
             and old_script.filled(lines or [], (box[0] + ox, box[1] + oy, box[2] + ox, box[3] + oy))]
    layout, more = [b for b in layout if b[1] not in drawn] + more, more + [["text", box] for box in drawn]
    layout += [["text", box] for box in drawn]
    old = old + [(kind, box, _vl_old(words, rectangle(box), to_display)) for kind, box in more]
    if sure is not None:
        sure.update({tuple(rectangle(box)): 0.0 for _, box in more})
    read_blocks = [box for kind, box, a in old if disagree or box in notes or doubtful(kind, box) or _vl_can_replace(a) and not printed(box)]
    out = read(read_blocks, carry_on=True) if read_blocks else []
    handwriting = disagree or bool(notes) or any(_vl_replaces(*pair(z, r)) for z, r, _ in out)
    # 2. otherwise: if the nonsense is spread over many short blocks (headings, bullet points), judge the page as a whole
    if VL_PAGE_RULE and not handwriting:
        nonsensical = [(box, a) for kind, box, a in old if kind not in VL_FORMULA and _vl_nonsense(_vl_join(a)) and not printed(box)]
        needed = max(VL_PAGE_MIN, VL_PAGE_SHARE * sum(1 for _, _, a in old for t in _vl_join(a) if _vl_wordlike(t)))
        if sum(_vl_nonsense(_vl_join(a)) for _, a in nonsensical) >= needed:
            rest = [box for box, _ in nonsensical if box not in read_blocks]
            out += read(rest, carry_on=True) if rest else []
            read_blocks += rest
            handwriting = _vl_whole_page([pair(z, r) for z, r, kind in out if kind not in VL_FORMULA], needed)
    # 3. Tables on which Tesseract and PaddleOCR often disagree have been filled in by hand. If they agree on half of it, it is a form with
    #    printed labels: then whatever both read the same stays (its centres go along), and the model only reads the rest (_vl_insert)
    tables = [box for kind, box in layout if kind == "table" and len(g := same(box, numbers)) - sum(g) >= TABLE_MIN and sum(g) < TABLE_AGREED * len(g)]
    for z, r, kind in read(tables, True, True) if tables else []:
        g = [(p, yes) for p, yes in numbers if r.contains(p)]
        fixed = [p for p, yes in g if yes]
        out.append((z, r, kind, fixed if len(fixed) >= TABLE_FIXED * len(g) else []))
    # 4. on pages with handwriting the other blocks of text (_vl_sufficient) and all formula blocks count too, except for pure print
    out += read([box for kind, box, _ in old if handwriting and box not in read_blocks and (VL_PAGE_RULE or kind in VL_FORMULA) and not printed(box, *VL_ALL_PRINTED)])
    TIMES.since("vl", t0)
    trusted = {tuple(r) for z, r, kind, *_ in out if sure and kind != "table" and kind not in VL_FORMULA and _vl_trusted(
        sure.get(tuple(r), 0.0), *pair(z, r), [yes for p, yes in single if r.contains(p)])}
    return (out, (img_rot, w0, h0), handwriting, trusted) if out else []


SCRIPT_UNREADABLE = 0.72   # the usual handwriting model is less sure than this of the first words of a block: it cannot read the script. Blocks in Kurrent 0.42 to
                          # 0.61, modern handwriting (blocks from 40 tokens on) 0.86 to 0.99
SCRIPT_TOKENS = 24        # shorter samples say too little
SCRIPT_AGREED = 0.5       # sometimes it invents fluent sentences and is sure of them: at least this share of its words has to be in the reading of Kurrent
                          # Transcriber too (modern handwriting 0.54 to 1.0, mostly above 0.75; Kurrent 0.18 to 0.38, with Qwen up to 0.58)
SCRIPT_VERY_SURE = 0.95   # ... otherwise that one counts, if it is this sure
SCRIPT_COMPARE = 90       # tokens that Kurrent Transcriber reads of the same block for this comparison, before it reads a whole page
SCRIPT_WORDS = 30, 8      # words of the usual model to compare, if it has already read the page (about as many as in a sample); fewer than 8 say too little
SCRIPT_CLEAR = 0.7, 0.8   # then so many of them have to be the same, and it has to be this sure of the whole block: Qwen can read the beginning of some pages in
                          # Kurrent and loses its way afterwards
SCRIPT_BEGINNING = 400    # pixels (5 cm) of the block at least, or a third of it: enough for the first words, and Kurrent Transcriber has less to look at
SCRIPT_PASSAGE = 1.5, 0.3   # a passage in old script on a printed page: in the reading of PaddleOCR fewer words per line or at least this share of them unknown (Kurrent
                          # 0.35 to 0.75). Three unreadable lines one below the other hardly occur in print: none on 17 pages
SCRIPT_BETTER = 0.15      # ... or in a passage if so many fewer of its words are unknown (an invoice in Kurrent 0.16 instead of 0.39; modern notes 0.17 instead of 0.20)
SCRIPT_SINGLE = 12        # at most so many single lines are read after the passages of a page
SCRIPT_MIN_SHORT = 0.85   # ... and it has to be this sure of them: a few words cannot be checked in another way
SCRIPT_UPRIGHT = 0.78     # Kurrent Transcriber is this sure of the first words of a page that lies right (0.85 to 0.99; upside down 0.41 to 0.69)
SCRIPT_MIN = 0.8          # less sure than this of the whole page is no reading (0.96 to 0.99)
SCRIPT_PER_LINE = 60      # tokens at most per line on the page (about 20 are usual): going round in circles then does not take minutes
SCRIPT_LINE = 1000        # number of the first block that Kurrent Transcriber has read (Word.line; the usual model starts at 0)
SCRIPT_FORMULAS = 0.2     # commands of LaTeX per line in its reading: from here on (and two at least) they are formulas, not old script
SCRIPT_NONSENSE = 0.4     # at most this share of its words may be nonsense (old spelling and names: 0.13 to 0.24)


def _old_script(service, rgb, lines, img_rot, px_per_pt, pimg, with_vl, report, frame=None, layout=None, read=None):
    """A page of handwriting that PaddleOCR finds line by line but cannot read (old_script.unreadable): if the usual handwriting model cannot read it either,
    it is probably Kurrent or Sütterlin, and Kurrent Transcriber reads the whole page. rgb: upright page image; lines: see old_script.lines_on_page.
    frame: the part of the image that the usual model gets (_vl_read). layout: list; if it is not old script, the layout of the page is added to it, so that
    _vl_read does not have to ask for it again. read: what the usual model has already read of the page, and how sure it was (_vl_read): saves its sample
    if both agree.
    -> [(turn: rotation of the image in all, rows of the page, lines of text, their words with boxes in pixels), …] (two for a double page) or None"""
    if not old_script.unreadable(lines):
        return None
    t0, found, out = time.perf_counter(), None, None
    try:
        usual, block = _script_beginning(*read, px_per_pt, rgb.shape) if read else (None, None)
        if usual is not None and _script_same(service, rgb, block, usual, report, SCRIPT_CLEAR[0]):
            return None                                         # a short cut. If it does not work, everything goes its usual way:
        usual = None                                            # what the usual model can read of the page, or None
        if with_vl:
            service.old_script_ahead(_script_memory)            # it is needed in any case: let it load its model while the usual one reads its sample
            usual, block, found = _script_sample(service, rgb, frame, report)
        if usual is not None and _script_same(service, rgb, block, usual, report):
            return None
        h, w = rgb.shape[:2]
        cut = old_script.gutter(lines, w, h)
        parts = [(0, w)] if cut is None else [(0, cut), (cut, w)]
        pages = []
        for x0, x1 in parts:
            inside = [(text, score, [(x - x0, y) for x, y in q]) for text, score, q in lines if x0 <= sum(x for x, _ in q) / 4 < x1]
            page = _read_old_script(service, rgb[:, x0:x1], inside, report)
            if page is None or usual is not None and page[1] < SCRIPT_VERY_SURE:
                return None
            turn, _, rows, texts, placed = page
            pages.append((turn, (x0, 0, x1 - x0, h), rows, texts, placed))
        if usual is not None and _script_agreed(usual, [z for *_, texts, _ in pages for z in texts]):
            return None                                         # both read the same: modern handwriting, and the usual model knows it better
        out = img_rot, px_per_pt, pages
        return out
    finally:
        if found is not None:
            if out is None and layout is not None:
                layout.append(found)
            else:
                service.vl_read(found[0], [], more=False)       # it can forget the page
        TIMES.since("vl", t0)


def _script_beginning(vl, sure, px_per_pt, shape):
    """What the usual model has read at the beginning of the largest block of text of a page (vl, sure: from _vl_read) -> (words as from _script_sample, or None
    if they are too few or it was not sure of the block; the beginning of the block in pixels)"""
    r = max(sure, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), default=None)
    # (the largest one of the whole page: if the model went round in circles there, its reading is missing in vl, and a printed footnote must not decide)
    lines = next((lines for lines, box, kind, *_ in (vl[0] if vl else []) if tuple(box) == r and kind != "table"), None)
    if lines is None or sure[r] < SCRIPT_CLEAR[1]:
        return None, None
    words = [t for z in lines for t in map(old_script.plain, z.split()) if len(t) >= 3][:SCRIPT_WORDS[0]]
    x0, y0, x1, y1 = (min(max(0, round(v * px_per_pt)), limit) for v, limit in zip(r, (shape[1], shape[0], shape[1], shape[0])))
    y1 = min(y1, y0 + max(SCRIPT_BEGINNING, (y1 - y0) // 3))
    return (words if len(words) >= SCRIPT_WORDS[1] else None), (x0, y0, x1, y1)


def _script_agreed(usual, lines, share=SCRIPT_AGREED):
    """Are enough of the words that the usual model has read (see _script_sample) in these lines of Kurrent Transcriber too?"""
    there = {old_script.plain(t) for z in lines for t in z.split()}
    return sum(t in there for t in usual) >= share * len(usual)


def _script_same(service, rgb, block, usual, report, share=SCRIPT_AGREED):
    """Does Kurrent Transcriber read the same at the beginning of this block as the usual model? Then it is modern handwriting. This takes a second, a whole page
    several. (If not, the whole page decides: Kurrent Transcriber may only have misread this block.)"""
    x0, y0, x1, y1 = block
    r = service.old_script(np.ascontiguousarray(rgb[y0:y1, x0:x1]), SCRIPT_COMPARE, **_script_reports(report))
    return r is not None and _script_agreed(usual, readers.vl_lines(r[0].replace("ſ", "s")), share)


def _script_reports(report):
    """What service.old_script reports while it works"""
    return dict(on_begin=lambda where: report("v", 0.0, T("reading old German handwriting"), clock=True, where=where),
                on_launch=lambda: report("v", 0.0, T("starting the handwriting model")), lacking=_script_memory)


def _script_memory():
    """(free, needed) in bytes if the memory is not enough to load Kurrent Transcriber, otherwise None"""
    return _memory_lacking(readers.SCRIPT_RESERVE, *_memory())


def _script_sample(service, rgb, frame, report):
    """What the usual handwriting model reads at the beginning of the largest block of text -> (words, only small letters and digits, or None if it cannot read
    it: it is not sure, goes round in circles or finds no text; the beginning of the block in pixels; layout of the page as from service.vl_layout, or None)"""
    where = "gpu" if readers.vl_available() else "cpu"
    report("v", 0.0, T("waiting for the graphics card") if where == "gpu" else T("waiting for the handwriting model"))
    layout = service.vl_layout(rgb[frame[1]:frame[3], frame[0]:frame[2]] if frame else rgb,
                               on_begin=lambda: report("v", 0.0, T("looking for handwriting"), clock=True, where=where),
                               on_launch=lambda: report("v", 0.0, T("starting the handwriting model"), where=where))
    if not layout:
        return None, None, None
    number, blocks = layout
    blocks = [box for kind, box in blocks if kind not in VL_WITHOUT and kind not in VL_FORMULA]
    if not blocks:
        return None, None, layout
    x0, y0, x1, y1 = block = max(blocks, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
    sample = service.vl_certain(number, block)
    block = [x0, y0, x1, min(y1, y0 + max(SCRIPT_BEGINNING, (y1 - y0) / 3))]
    if sample is None or sample[0] < SCRIPT_UNREADABLE or sample[1] < SCRIPT_TOKENS or VL_REPEATS.search("".join(sample[2].split())):
        return None, None, layout
    words = [old_script.plain(t) for z in readers.vl_lines(sample[2]) for t in z.split()][:-1]          # (the last one may be cut off)
    ox, oy = (frame[0], frame[1]) if frame else (0, 0)
    (x0, y0), (x1, y1) = ((min(max(0, round(x) + ox), rgb.shape[1]), min(max(0, round(y) + oy), rgb.shape[0])) for x, y in (block[:2], block[2:]))
    return [t for t in words if len(t) >= 3] or None, (x0, y0, x1, y1), layout


def _old_passages(service, rgb, lines, img_rot, px_per_pt, read, formulas, report):
    """Passages in old script on a page that is printed for the most part (work sheets, forms, books about it): Kurrent Transcriber only reads these parts of the
    image. lines: see old_script.lines_on_page; read: what the usual model has read of the page, and how sure it was (_vl_read); formulas: their rectangles. -> as from _old_script"""
    t0, out, known = time.perf_counter(), [], [tuple(v * px_per_pt for v in r) for r in formulas]
    found = [(p, False) for p in old_script.passages(lines, rgb.shape[1], rgb.shape[0], known=known)]
    while found:
        ((x0, y0, x1, y1), inside), rest = found.pop(0)
        known.append((x0, y0, x1, y1))
        area = pymupdf.Rect(*(v / px_per_pt for v in (x0, y0, x1, y1)))
        bad = [text for text, score, _ in inside if score < old_script.UNREADABLE]
        words = [t for text in bad for t in text.split() if _vl_wordlike(t)]
        # Print that is hard to read has known words. (Of some hands PaddleOCR reads hardly a word per line)
        usual, usual_lines = _script_usual(*read, area)
        # If the usual model could read the passage, it is modern handwriting
        if usual < SCRIPT_CLEAR[1] and (
                rest or len(words) < SCRIPT_PASSAGE[0] * len(bad) or _vl_nonsense(words) >= SCRIPT_PASSAGE[1] * len(words)):
            page = _read_old_script(service, rgb[y0:y1, x0:x1], [(text, score, [(min(max(x, x0), x1) - x0, min(max(y, y0), y1) - y0) for x, y in q])
                                                                 for text, score, q in inside], report, passage=True, short=rest)
            if page is not None and (usual < SCRIPT_UNREADABLE or page[1] >= SCRIPT_VERY_SURE or _script_nonsense(usual_lines) - _script_nonsense(page[3]) >= SCRIPT_BETTER):
                turn, _, rows, texts, placed = page
                out.append((turn, (x0, y0, x1 - x0, y1 - y0), rows, texts, placed))
        if not found and not rest and out:                      # then the single lines that cannot be read are probably in old script too (forms, headings)
            found = [(p, True) for p in old_script.passages(lines, rgb.shape[1], rgb.shape[0], 1, known)][:SCRIPT_SINGLE]
    TIMES.since("vl", t0)
    return (img_rot, px_per_pt, out) if out else None


def _script_usual(vl, sure, area):
    """What the usual model has read in this part of the page (vl, sure: from _vl_read) -> (how sure it was on average, 0.0 if it has read hardly anything
    there; its lines)"""
    read = {tuple(r): lines for lines, r, kind, *_ in (vl[0] if vl else []) if kind != "table"}
    asked = [(r, (pymupdf.Rect(r) & area).get_area()) for r, how_sure in sure.items() if how_sure]
    total = sum(share for _, share in asked)
    if total < 0.3 * area.get_area():
        return 0.0, []
    return sum(sure[r] * share for r, share in asked if r in read) / total, [z for r, share in asked if share > 0.5 * pymupdf.Rect(r).get_area() for z in read.get(r, [])]


def _script_nonsense(lines):
    """Share of the words in these lines that are unknown (0.0 for a few words, which say too little)"""
    words = [t for t in _vl_join([t for z in lines for t in z.split()]) if _vl_wordlike(t)]
    return _vl_nonsense(words) / len(words) if len(words) >= SCRIPT_WORDS[1] else 0.0


def _read_old_script(service, rgb, lines, report, passage=False, short=False):
    """-> (turn, how sure, rows, texts, placed) of a single page, see _old_script, or None. The script says nothing to the orientation detection of Tesseract, but the
    model is clearly surest of a page that lies right. passage: part of a page that does lie right; short: a single line or two."""
    first, where_from = 90 if old_script.sideways(lines) and not passage else 0, _script_reports(report)
    best = 0.0, None, None
    for turn in (first,) if passage else (first, first + 180):
        image = np.ascontiguousarray(np.rot90(rgb, turn // 90))
        if short:                                               # (nothing to try first)
            best = 1.0, turn, image
            break
        sample = service.old_script(image, **where_from)
        if sample is None:
            return None
        if sample[1] > best[0]:
            best = sample[1], turn, image
        if sample[1] >= SCRIPT_UPRIGHT:
            break
    _, turn, image = best
    r = service.old_script(image, 300 + SCRIPT_PER_LINE * len(lines), **where_from) if image is not None else None
    if r is None or not r[2] or r[1] < (SCRIPT_MIN_SHORT if short else SCRIPT_MIN):
        return None
    text, sure, _ = r
    if len(re.findall(r"\\[a-zA-Z]{2,}", text)) >= max(2, SCRIPT_FORMULAS * len(text.split("\n"))):
        return None                                             # it writes formulas in LaTeX: notes with handwritten formulas
    texts = readers.vl_lines(text.replace("ſ", "s"))
    words = [t for t in _vl_join([t for z in texts for t in z.split()]) if _vl_wordlike(t)]
    if not words if short else len(words) < 8 or _vl_nonsense(words) > SCRIPT_NONSENSE * len(words):
        return None
    ink = old_script.ink(image)
    sides = old_script.columns(old_script.turned(lines, turn, rgb.shape[1], rgb.shape[0]), ink)
    return turn, sure, [r for side in sides for r in side], texts, old_script.place(texts, sides, ink)


def _insert_old_script(words, script, pimg):
    """Put the pages read by Kurrent Transcriber in place of what the program has read there. Lines that PaddleOCR could read (print, a clear note) stay if the
    model has read (almost) the same: the program knows single letters and digits better there."""
    img_rot, px_per_pt, pages = script
    w0, h0 = pimg.rgb.shape[1] / pimg.scale, pimg.rgb.shape[0] / pimg.scale          # unrotated, in pt
    old, out = list(words), []
    w_image, h_image = (v * px_per_pt for v in ((h0, w0) if img_rot in (90, 270) else (w0, h0)))
    for n, (turn, (x_part, y_part, w_part, h_part), rows, texts, placed) in enumerate(pages):
        rot = (img_rot + turn) % 360
        # Part of a page (double page, passage): it has its own coordinates. Its corner in the image that lies as img_rot says, in pixels, comes after turning back
        w_turned, h_turned = (h_part, w_part) if turn in (90, 270) else (w_part, h_part)

        def to_page(box, turn=turn, x_part=x_part, y_part=y_part, w_turned=w_turned, h_turned=h_turned):
            pts = _to_page([(box[0], box[1]), (box[2], box[3])], turn, w_turned, h_turned) if turn else [(box[0], box[1]), (box[2], box[3])]
            x0, y0, x1, y1 = _bbox([((x + x_part) / px_per_pt, (y + y_part) / px_per_pt) for x, y in pts])
            w1, h1 = (h0, w0) if img_rot in (90, 270) else (w0, h0)
            return _bbox(_to_page([(x0, y0), (x1, y1)], img_rot, w1, h1)) if img_rot else (x0, y0, x1, y1)

        def in_part(w, turn=turn, x_part=x_part, y_part=y_part, w_part=w_part, h_part=h_part):
            """Middle of an old word in the image of this part, or None if it is outside (the edges of the page do not count)"""
            x0, y0, x1, y1 = _bbox(_rotate_pts([(w.x0, w.y0), (w.x1, w.y1)], img_rot, w0, h0)) if img_rot else (w.x0, w.y0, w.x1, w.y1)
            x, y = (x0 + x1) / 2 * px_per_pt - x_part, (y0 + y1) / 2 * px_per_pt - y_part
            if x < 0 < x_part or y < 0 < y_part or x >= w_part and x_part + w_part < w_image - 2 or y >= h_part and y_part + h_part < h_image - 2:
                return None
            return _rotate_pts([(x, y)], turn, w_part, h_part)[0] if turn else (x, y)
        there = collections.defaultdict(list)                    # what the program has read in each line of the image: it can be less than PaddleOCR (blackletter)
        for w in old:
            at = in_part(w)
            row = next((r for r in rows if r.contains(*at)), None) if at is not None else None
            if row is not None:
                there[id(row)].append((at[0], w.text))
        stays = {id(row) for (row, _), text in zip(placed, texts) if row is not None and row.score >= old_script.READABLE and all(
            old_script.similar(t, text) >= old_script.SAME for t in (row.text, " ".join(t for _, t in sorted(there[id(row)]))))}
        inserted = [(ws[0][1], text) for (r, ws), text in zip(placed, texts) if ws and id(r) not in stays]
        for row in rows:                                         # a readable line in the image without a line of the model: it has overlooked it, or has read it
            if row.score >= old_script.READABLE and not any(row is r for r, _ in placed):         # together with its neighbour
                near = (text for box, text in inserted if abs((box[1] + box[3]) / 2 - (row.left + row.right) / 2) < 1.5 * row.height)
                if not old_script.plain(row.text) or not any(old_script.plain(row.text) in old_script.plain(text) for text in near):
                    stays.add(id(row))
        remaining = []
        for w in old:
            at = in_part(w)
            row = next((r for r in rows if r.contains(*at)), None) if at is not None else None
            if at is None or row is not None and id(row) in stays:
                remaining.append(w)
        old = remaining
        for i, (row, ws) in enumerate(placed):
            if row is not None and id(row) in stays:
                continue
            for k, (text, box) in enumerate(ws):
                b = to_page(box)
                out.append(Word(text, 90.0, b[0], b[1], b[2], b[3], (-rot) % 360, VL_VAR, ("V", SCRIPT_LINE + n, i), None, (n, i, k), 1))
    return old + out


def _vl_join(ts):
    """Join words hyphenated at the end of a line ("Beschleunig-" + "ungsmessung"): their halves are not nonsense."""
    out, i = [], 0
    while i < len(ts):
        t = ts[i]
        if t.endswith("-") and len(t) > 2 and i + 1 < len(ts) and ts[i + 1][:1].islower():
            out.append(t[:-1] + ts[i + 1])
            i += 2
        else:
            out.append(t)
            i += 1
    return out


def _vl_wordlike(t):
    """A letter word (at least 3 letters), not in formula notation"""
    w = t.strip(".,;:()[]{}")
    formula = bool(_VL_FORMULA_CHARS.search(w)) or (bool(w) and all(c in "=+<>-/|" for c in w))
    return sum(c.isalpha() for c in lexicon.core_of(t)) >= 3 and not formula


def _vl_nonsense(ts):
    return sum(1 for t in ts if _vl_wordlike(t) and not lexicon.is_valid(t)
               and not _VL_IDENTIFIER.match(lexicon.core_of(t)))


def _vl_can_replace(old):
    """Could a block of the handwriting model replace these words of the program (in reading order)? _vl_replaces requires the model to
    read at least max(VL_LESS_MIN, VL_LESS x letter words) less nonsense, so the reading of the program has to contain that much
    nonsense already (the model cannot read less than none). This is certain before the model reads the block."""
    old = _vl_join(old)
    return _vl_nonsense(old) >= max(VL_LESS_MIN, VL_LESS * sum(1 for t in old if _vl_wordlike(t)))


def _vl_to_display(img_rot, w0, h0):
    """-> function: word -> box in display coordinates (rotated like the image for the handwriting model)"""
    def to_display(w):
        return pymupdf.Rect(_bbox(_rotate_pts([(w.x0, w.y0), (w.x1, w.y1)], img_rot, w0, h0))) if img_rot else \
            pymupdf.Rect(w.x0, w.y0, w.x1, w.y1)
    return to_display


def _vl_in_block(ws, rect, to_display):
    """[(word, box)] of the words whose centre is in the block (2 pt margin)"""
    reach = rect + (-2, -2, 2, 2)
    return [(w, b) for w, b in ((w, to_display(w)) for w in ws) if reach.contains((b.tl + b.br) / 2)]


def _vl_old(words, rect, to_display):
    """The words of the program in a block of the handwriting model, in reading order"""
    return [w.text for _, ws in _vl_old_lines(_vl_in_block(words, rect, to_display))
            for w, _ in sorted(ws, key=lambda x: x[1].x0)]


def _vl_replaces(old, new):
    """Does the reading of the handwriting model (words new) replace that of the program in the same block (words old, in reading order)?
    Yes, if it contains clearly less nonsense (letter words that are not a word, "Rarhanyy"; formula notation, identifiers such as
    "rP1-P2" and hyphenation at the end of a line do not count) and does not read fewer valid words. The program reads printed text almost
    without nonsense, so the model hardly replaces anything there; in handwriting the program reads a lot of it. Simulation
    (2026-12-07): development 5140 -> 5221 hits, junk 532 -> 464 (handwriting 207 -> 288 of 406), regression unchanged; the earlier
    rule "more valid words" lost formula lines ("φ = φ₀ − Δφ" does not count as a word) and brought junk into running text and
    screenshots."""
    old, new = _vl_join(old), _vl_join(new)
    words = sum(1 for t in old if _vl_wordlike(t))
    return _vl_nonsense(old) - _vl_nonsense(new) >= max(VL_LESS_MIN, VL_LESS * words) and _vl_keeps(old, new)


def _vl_keeps(old, new):
    """Does the new reading have (almost) as many valid words as the old one, or as many letters in valid words? In handwriting the program often reads a
    long word as several short ones that happen to exist ("Hei ste una" for "Herstellung")."""
    old, new = ([t for t in x if lexicon.is_valid(t)] for x in (old, new))
    return len(new) >= VL_VALID_STAYS * len(old) or VL_LETTERS and sum(map(len, new)) >= sum(map(len, old))


def _vl_whole_page(pairs, needed):
    """Handwriting even though no block replaces by itself? A page of many short blocks (headings, bullet points) has only one or two
    reading errors per block, too few for _vl_replaces. Then its blocks count together: the model has to turn at least half of
    their nonsense into valid words, at least needed words in total, and must not lose any valid ones.
    pairs: [(words of the program, words of the model)] of the blocks of text. Simulation 2026-12-23: notebook pages 533 -> 541 of
    611 handwritten words, nothing else changed on the development pages."""
    pairs = [(a, n) for a, n in ((_vl_join(a), _vl_join(n)) for a, n in pairs) if _vl_nonsense(a)]
    old, new = sum(_vl_nonsense(a) for a, _ in pairs), sum(_vl_nonsense(n) for _, n in pairs)
    return (old - new >= max(needed, VL_PAGE_CORRECTED * old) and
            sum(lexicon.is_valid(t) for _, n in pairs for t in n) >= sum(lexicon.is_valid(t) for a, _ in pairs for t in a))


def _vl_sufficient(old, new):
    """Is the reading of a block of text good enough on a page that certainly contains handwriting (another block replaces by
    _vl_replaces)? There the model almost always reads better, even where the nonsense only stays the same (short lines, headings,
    valid words that are wrong): no more nonsense and hardly fewer valid words are enough. Simulation 2026-12-23 (84 development and
    13 notebook pages): handwriting 829 -> 893 of 1017 words, the other 5102 words unchanged; applied to all pages, print lost
    13 words and gained 50 wrong ones."""
    old, new = _vl_join(old), _vl_join(new)
    return _vl_nonsense(new) <= _vl_nonsense(old) and _vl_keeps(old, new)


def _typed(w):
    """Is this word of the program certainly typed text, not a part of a formula? Long enough, only letters, read with confidence, and known (or very long)"""
    core = lexicon.core_of(w.text)
    return (core.isalpha() and len(core) >= 5 and (w.support > 1 and w.conf >= 80 or w.conf >= 95)
            and (lexicon.is_valid(core) or len(core) >= 8 and w.conf >= 97))


def _vl_corrected(lines, old):
    """The reading of GLM-OCR (lines) with unknown words replaced by similar known ones that the program has read at about the same place (words old, in
    reading order): "Rechttek" -> "Rechteck". Right 14 times and never wrong on 60 development pages. Not for Qwen: its unknown words are mostly right."""
    known = [(k / len(old), core) for k, w in enumerate(old) if w.conf >= 80 and len(core := lexicon.core_of(w.text)) >= 4 and core.isalpha() and lexicon.in_dictionary(core)]
    n, there, k, out = sum(len(z.split()) for z in lines), {old_script.plain(t) for z in lines for t in z.split()}, 0, []
    for z in lines:
        new = []
        for t in z.split():
            core, k = lexicon.core_of(t), k + 1
            if len(core) >= 4 and _vl_wordlike(t) and not lexicon.is_valid(t):
                like = [(difflib.SequenceMatcher(None, core.lower(), c.lower()).ratio() - 0.3 * abs(at - (k - 1) / n), c) for at, c in known
                        if abs(len(c) - len(core)) <= 2 and old_script.plain(c) not in there]
                if like and max(like)[0] >= VL_LIKE:
                    t = t.replace(core, max(like)[1])
                    there.add(old_script.plain(t))
            new.append(t)
        out.append(" ".join(new))
    return out


def _vl_trusted(sure, old, new, same):
    """Does the reading of a block count because the model is sure of it, although it has not clearly less nonsense (_vl_replaces) and the page does not look like
    handwriting? sure: 0 to 1; same: [did Tesseract and PaddleOCR read this word the same?, …]. That is neat handwriting: the program reads a good half of it, and many
    of its mistakes are valid words. Or the program has found only a few words of the block."""
    if _vl_sufficient(old, new) and len(same) >= VL_BY_HAND_MIN and any(sure >= p and sum(same) < agreed * len(same) for p, agreed in VL_SURE):
        return True
    old, new = _vl_join(old), _vl_join(new)
    return (sure >= VL_MORE[0] and sum(map(lexicon.is_valid, new)) >= VL_MORE[1] * sum(map(lexicon.is_valid, old)) + VL_MORE[2]
            and _vl_nonsense(new) <= VL_MORE[3] * sum(map(_vl_wordlike, new)))


def _vl_old_lines(inside):
    """Words of the program in a block [(word, box)] -> old lines [[middle, [(word, box), …]], …] (by their middle)"""
    height = sorted(b.height for _, b in inside)[len(inside) // 2] if inside else 0
    lines = []
    for w, b in sorted(inside, key=lambda x: (x[1].y0 + x[1].y1) / 2):
        m = (b.y0 + b.y1) / 2
        if lines and abs(m - lines[-1][0]) <= 0.5 * height:
            lines[-1][1].append((w, b))
        else:
            lines.append([m, [(w, b)]])
    return lines


def _vl_insert(words, weights, vl):
    """Put blocks of the handwriting model in place of the words the program has read there, where the model reads clearly less
    nonsense (_vl_replaces), so almost only in handwriting; formula blocks of the model also on pages on which a block is already being
    replaced (handwriting) if they do not contain more nonsense.
    The model reads handwritten formulas much better than PP-FormulaNet, printed ones worse (formula test 2026-12-07: notebook 35 -> 13 %
    character errors, a printed sheet 6 -> 23 % if all formula blocks replace). Position of the words as with the formulas:
    aligned to the old words character by character (_formula_places), otherwise distributed over the line (the lines share
    the height of the block)."""
    if not vl or not vl[0]:
        return words, weights
    blocks, (img_rot, w0, h0), *page = vl
    shown_w, shown_h = (h0, w0) if img_rot in (90, 270) else (w0, h0)
    to_display = _vl_to_display(img_rot, w0, h0)                     # word -> box in display coordinates

    def to_page(r):
        return _bbox(_to_page([(r[0], r[1]), (r[2], r[3])], img_rot, shown_w, shown_h)) if img_rot else tuple(r)
    rot = (-img_rot) % 360

    def im_block(ws, rect):
        return _vl_in_block(ws, rect, to_display)
    plan, tables = [], [(i, z, r, a[1]) for i, (z, r, *a) in enumerate(blocks) if a[:1] == ["table"]]     # first decide for all blocks, then insert
    for i, (lines, rect, *kind) in enumerate(blocks):
        if kind[:1] == ["table"]:
            continue
        old = _vl_old(words, rect, to_display)                # (as in _vl_read when choosing the blocks)
        new = [t for z in lines for t in z.split()]
        plan.append((i, lines, rect, kind[0] if kind else "", old, new, _vl_replaces(old, new)))
    handwriting = any(p[6] for p in plan) or any(page[:1])   # (page: judgement of _vl_read about the whole page, and the blocks that count anyway)
    trusted = page[1] if len(page) > 1 else ()
    out = list(words)
    for i, lines, rect, kind, old, new, yes in plan:
        if not yes and tuple(rect) not in trusted and not (handwriting and (_vl_nonsense(_vl_join(new)) <= _vl_nonsense(_vl_join(old)) if kind in VL_FORMULA
                                            else VL_PAGE_RULE and _vl_sufficient(old, new))):
            continue
        inside = im_block(out, rect)
        if kind in VL_FORMULA:                          # typed words between formulas, which the model likes to leave out, stay where they are
            there = old_script.plain(" ".join(lines))
            inside = [(w, b) for w, b in inside if old_script.plain(w.text) in there or not _typed(w)]
        old_lines = _vl_old_lines(inside)
        gone = {id(w) for w, _ in inside}
        order = min((w.order for w, _ in inside if w.order is not None), default=None)
        out = [w for w in out if id(w) not in gone]
        old_words = [(w, b, zi) for zi, (_, ws) in enumerate(old_lines) for w, b in sorted(ws, key=lambda x: x[1].x0)]
        places = _formula_places(lines, old_words)
        widths = sorted(b.width / len(n) for w, b in inside if (n := _comparable(w.text)))
        cw = FORMULA_CHAR_WIDTH * widths[len(widths) // 2] if widths else None
        h = rect.height / len(lines)
        for j, z in enumerate(lines):
            tokens = z.split()
            band = pymupdf.Rect(rect.x0, rect.y0 + j * h, rect.x1, rect.y0 + (j + 1) * h)
            for k, (text, b) in enumerate(zip(tokens, places[j] or _formula_line_spread(tokens, band, cw))):
                if places[j]:                           # as in _insert_formulas: flat, not beyond the block
                    hb = min(b.height, 2 * b.width / max(1, len(text)))
                    b = pymupdf.Rect(b.x0, (b.y0 + b.y1 - hb) / 2, b.x1, (b.y0 + b.y1 + hb) / 2)
                    if b.x0 < rect.x0 or b.x1 > rect.x1:
                        wide = min(b.width, rect.width)
                        x0 = min(max(b.x0, rect.x0), rect.x1 - wide)
                        b = pymupdf.Rect(x0, b.y0, x0 + wide, b.y1)
                b = to_page((b.x0, b.y0, b.x1, b.y1))
                out.append(Word(text, 90.0, b[0], b[1], b[2], b[3], rot, VL_VAR, ("V", i, j), None,
                                order + (j, k) if order is not None else None, 1))
    for i, lines, rect, agreed in tables:
        inside = im_block(out, rect)
        fixed = {id(w) for w, b in inside if any(b.contains(p) for p in agreed)}
        places = _table_places(lines, inside, rect)     # for each word (box, old word at this spot or None)
        new = [(j, k, t, b) for j, (z, l) in enumerate(zip(lines, places)) for k, (t, (b, w)) in enumerate(zip(z.split(), l)) if id(w) not in fixed]
        if fixed:                                       # do not write once more what stays, even if the assignment went wrong
            matched = {id(w) for l in places for _, w in l}
            remaining = collections.Counter(_table_core(w.text) for w, _ in inside if id(w) in fixed - matched)
            new = [x for x in new if not remaining[_table_core(x[2])] or remaining.subtract([_table_core(x[2])])]
        if not _table_replaces([w.text for w, _ in inside if id(w) not in fixed], [t for _, _, t, _ in new], bool(fixed)):
            continue
        gone = {id(w) for w, _ in inside} - fixed
        order = min((w.order for w, _ in inside if w.order is not None), default=None)
        out = [w for w in out if id(w) not in gone]
        for j, k, text, b in new:
            b = to_page((b.x0, b.y0, b.x1, b.y1))
            out.append(Word(text, 90.0, b[0], b[1], b[2], b[3], rot, VL_VAR, ("V", i, j), None, order + (j, k) if order is not None else None, 1))
    return out, weights


def _table_core(t):
    return t.lower().strip(".,;:()[]{}|")


def _table_replaces(old, new, form=False):
    """Does the reading of the model (new) replace the words of a table on which Tesseract and PaddleOCR disagree (old)? No, if it reads almost the same there
    (they were printed or clearly written), much less (something skipped) or more nonsense. In a form also not if it reads much more:
    then the assignment to the words that stay has failed."""
    def cores(ws):
        return collections.Counter(_table_core(w) for w in ws if any(c.isalnum() for c in w))         # (0,6 is not 0.6)
    a, n = cores(old), cores(new)
    same_count = sum((a & n).values())
    return (same_count < TABLE_SAME * sum(a.values()) and sum(n.values()) >= 0.6 * sum(a.values()) and not (form and sum(n.values()) > 1.5 * sum(a.values()) + 2)
            and _vl_nonsense(_vl_join(new)) <= _vl_nonsense(_vl_join(old)))


def _table_places(lines, inside, rect):
    """Where the words of a table are: the model does not say, but the old reading does, because even misread words are in the right place.
    Sometimes the model writes one line per table row, sometimes one per cell. Per row: first assign the lines to each other in order (the most
    similar ones), then word by word (_table_words); a line without a counterpart lies between its neighbours. Per cell: all words in a row.
    inside: [(old word, box)] -> for each line [(Rect, old word at this spot or None) per word]"""
    old_words = [[(_comparable(w.text), b, z, w) for w, b in sorted(ws, key=lambda x: x[1].x0)] for z, (_, ws) in enumerate(_vl_old_lines(inside))]
    new_words = [[(t, j) for t in z.split()] for j, z in enumerate(lines)]
    if len(new_words) > 1.5 * len(old_words):
        orientation = iter(_table_words([w for z in new_words for w in z], [w for z in old_words for w in z], rect, True))
        return [[next(orientation) for _ in z] for z in new_words]
    def similar(x, y):
        return difflib.SequenceMatcher(None, _comparable(x), "".join(t[0] for t in y), autojunk=False).ratio()

    def side_by_side(row, cells):
        return all(min(a[1].x1, b[1].x1) - max(a[1].x0, b[1].x0) < 0.3 * min(a[1].width, b[1].width) for a in row for b in cells)
    pair = dict(_best_sequence([[similar(x, y) + 0.05 for y in old_words] for x in lines]))
    rows, taken = {}, set(pair.values())
    for j, i in pair.items():
        # Cells of a row at different heights (handwriting, formulas) have become several old lines: a neighbouring one without a counterpart belongs to
        # the row if it stands beside its words (not below, like the 92 in "²³⁵₉₂U") and makes it more similar to the line of the model (about half of its
        # characters are found there)
        rows[j] = old_words[i]
        for step in (-1, 1):
            k = i + step
            while 0 <= k < len(old_words) and k not in taken and side_by_side(rows[j], old_words[k]):
                both = sorted(((c, b, i, w) for c, b, _, w in rows[j] + old_words[k]), key=lambda t: t[1].x0)
                if similar(lines[j], both) <= similar(lines[j], rows[j]):
                    break
                rows[j] = both
                taken.add(k)
                k += step
    out = [_table_words(z, rows[j], pymupdf.Rect(rect.x0, rows[j][0][1].y0, rect.x1, rows[j][0][1].y1), False) if j in pair else None for j, z in enumerate(new_words)]
    for j, z in enumerate(new_words):
        if out[j] is None:
            before, after = next((k for k in range(j - 1, -1, -1) if out[k]), None), next((k for k in range(j + 1, len(new_words)) if k in pair), None)
            y0 = max(b.y1 for b, _ in out[before]) if before is not None else rect.y0
            y1 = min(b.y0 for b, _ in out[after]) if after is not None else rect.y1
            h = max(2.0, (y1 - y0) / ((after if after is not None else len(new_words)) - j))
            like = min(((abs(k - j), k) for k in pair if len(out[k]) == len(z)), default=None)          # columns as in the nearest line with the same number of words
            columns = [(b.x0, b.x1) for b, _ in out[like[1]]] if like else [(rect.x0 + k * rect.width / len(z), rect.x0 + (k + 0.9) * rect.width / len(z)) for k in range(len(z))]
            out[j] = [(pymupdf.Rect(x0, y0, x1, y0 + 0.9 * h), None) for x0, x1 in columns]
    return out


def _best_sequence(good):
    """[(i, j), …]: assignment in fixed order with the largest sum of good[i][j] (dynamic programming)"""
    n, m = len(good), len(good[0]) if good else 0
    score = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            score[i][j] = max(score[i + 1][j], score[i][j + 1], good[i][j] + score[i + 1][j + 1])
    out, i, j = [], 0, 0
    while i < n and j < m:
        if score[i][j] == good[i][j] + score[i + 1][j + 1]:
            out.append((i, j))
            i, j = i + 1, j + 1
        elif score[i][j] == score[i + 1][j]:
            i += 1
        else:
            j += 1
    return out


def _table_words(new_words, old_words, rect, per_cell):
    """Words of the model [(word, line)] in reading order distributed to the old ones [(characters, box, line, word)]: the most similar ones to each other, otherwise
    in order; words without a counterpart lie in the gap between their neighbours. per_cell: a line break of the model says nothing.
    -> [(Rect, old word or None) per word]"""
    n, m = len(new_words), len(old_words)
    good = [[max(0.05, difflib.SequenceMatcher(None, k, a[0], autojunk=False).ratio() - 0.2) for a in old_words] for k in (_comparable(t) for t, _ in new_words)]
    orientation = [None] * n                                  # for each word (box, old line, old word)
    for i, j in _best_sequence(good):
        orientation[i] = old_words[j][1:]
    width = sorted(b.width / max(1, len(t)) for t, b, *_ in old_words)[m // 2] if old_words else rect.width / 60
    i = 0
    while i < n:
        if orientation[i] is not None:
            i += 1
            continue
        j = i
        while j < n and orientation[j] is None:
            j += 1
        before, after = orientation[i - 1] if i else None, orientation[j] if j < n else None
        tokens = [t for t, _ in new_words[i:j]]
        needed = sum(len(t) + 1 for t in tokens) * width
        if before and after and before[1] == after[1]:         # the same line: in between
            spot = [(before[0].x1, after[0].x0, before[0], len(tokens))]
        elif before and (per_cell or new_words[i][1] == new_words[i - 1][1] and new_words[j - 1][1] == new_words[i][1]) and (rect.x1 - before[0].x1 > 0.4 * needed or not after):
            spot = [(before[0].x1, rect.x1, before[0], len(tokens))]
        elif after and (per_cell or new_words[i][1] == new_words[j][1]):
            spot = [(rect.x0, after[0].x0, after[0], len(tokens))]
        else:                                          # lines of their own between the neighbours
            nr = sorted({z for _, z in new_words[i:j]})
            y0, y1 = before[0].y1 if before else rect.y0, after[0].y0 if after else rect.y1
            h = max(2.0, (y1 - y0) / len(nr))
            spot = [(rect.x0, rect.x1, pymupdf.Rect(rect.x0, y0 + k * h, rect.x1, y0 + (k + 0.9) * h), sum(z == x for _, z in new_words[i:j])) for k, x in enumerate(nr)]
        k = i
        for x0, x1, height, count in spot:
            chars_ = [len(t) + 1 for t, _ in new_words[k:k + count]]
            x1 = max(x0 + 1, min(x1, x0 + 1.5 * sum(chars_) * width) if len(spot) == 1 else x1)
            for c in chars_:
                w = (x1 - x0) * c / sum(chars_)
                orientation[k] = (pymupdf.Rect(x0, height.y0, x0 + 0.95 * w, height.y1), None, None)
                x0, k = x0 + w, k + 1
        i = j
    return [(b, w) for b, _, w in orientation]


def _agreement(paddle, tess):
    """(letter words of PaddleOCR with three letters or more, how many of them Tesseract read the same at the same spot, [(box, the same?), …], the same for all
    words and numbers); upper and lower case and punctuation do not count"""
    def compare(core, at_least):
        lines, single = collections.defaultdict(list), []
        for w in tess:
            if k := core(w.text):
                y = (w.rect.y0 + w.rect.y1) / 2
                lines[int(y // 20)].append((k, (w.rect.x0 + w.rect.x1) / 2, y))
        for w in paddle:
            k, r = core(w.text), w.rect
            if len(k) >= at_least:
                z = int((r.y0 + r.y1) / 2 // 20)
                single.append((r, any(k == a and r.x0 - 3 <= x <= r.x1 + 3 and r.y0 - 3 <= y <= r.y1 + 3 for i in (z - 1, z, z + 1) for a, x, y in lines[i])))
        return single
    single = compare(lambda t: "".join(c for c in t.lower().replace("ſ", "s") if c.isalpha()), 3)
    return len(single), sum(g for _, g in single), single, compare(lambda t: "".join(c for c in t.lower() if c.isalnum()), 1)


def _fraktur_without_paddle(regions, paddle, words):
    """The Fraktur regions of a page in which PaddleOCR does not read along. Fraktur reported by the script detection: always. An
    image that was only read with the Fraktur model as a trial because it had been read badly (_Trial): only if PaddleOCR does not
    read clearly more valid text there than the program with the Fraktur model (FRAKTUR_TRIAL_GAIN). A blurred form or handwriting is
    read badly too; there the Fraktur model did a little better than deu, PaddleOCR much better than both, and was discarded
    all the same (slide with a filled-in daily plan: 62 instead of 129 of 148 words). PaddleOCR reads real Fraktur worse than the
    Fraktur model; there it stays out."""
    out = []
    for r in regions or []:
        if isinstance(r, _Trial):
            reg = pymupdf.Rect(r)
            p = readers.valid_chars([w for w in paddle if reg.contains((w.rect.tl + w.rect.br) / 2)])
            t = readers.valid_chars([w for w in words
                                              if reg.contains(pymupdf.Point((w.x0 + w.x1) / 2, (w.y0 + w.y1) / 2))])
            if p > FRAKTUR_TRIAL_GAIN * t:
                continue
        out.append(r)
    return out


def _paddle_unwarped(paddle, rgb, images, px_per_pt, service):
    """PaddleOCR also reads stretched images (pixels not square on the page) unwarped, and the reading with more valid text counts, as in
    the program itself (_reread_regions; organization chart, stretched by 1.26: 173 -> 183 of 197 words). Images that almost fill the
    whole page stay: those are scans, often faxes with naturally rectangular pixels that are displayed correctly.
    -> readings, replaced in the image if necessary"""
    for rect, k in images:
        x0, y0, x1, y1 = (int(v * px_per_pt) for v in rect)
        crop = rgb[y0:y1, x0:x1]
        if max(k, 1 / k) <= STRETCHED or crop.size == 0 or crop.size >= 0.9 * rgb.size:
            continue
        size = (crop.shape[1], max(1, round(crop.shape[0] / k)))
        t0 = time.perf_counter()
        lines = service.read(cv2.resize(crop, size, interpolation=cv2.INTER_AREA if k > 1 else cv2.INTER_CUBIC))
        TIMES.since("p", t0)
        if lines is None:
            continue
        new = readers.paddle_words(lines, px_per_pt)
        fy = crop.shape[0] / size[1]                   # back to the stretched position on the page
        ox, oy = x0 / px_per_pt, y0 / px_per_pt
        for p in new:
            r = p.rect
            p.rect = pymupdf.Rect(ox + r.x0, oy + r.y0 * fy, ox + r.x1, oy + r.y1 * fy)
            if p.line:
                p.line = (ox + p.line[0], oy + p.line[1] * fy, ox + p.line[2], oy + p.line[3] * fy)
        region = pymupdf.Rect(rect)
        old = [p for p in paddle if region.contains((p.rect.tl + p.rect.br) / 2)]
        if readers.valid_chars(new) > readers.valid_chars(old):
            paddle = [p for p in paddle if not region.contains((p.rect.tl + p.rect.br) / 2)] + new
    return paddle


def _affine_box(b, m, scale_in, scale_out):
    """Convert a rectangle (pt) with an affine transformation between two pixel grids -> bounding
    rectangle (pt). scale_in/scale_out: pixels per pt before and after the transformation."""
    pts = np.array([[b[0], b[1]], [b[2], b[1]], [b[0], b[3]], [b[2], b[3]]], np.float64) * scale_in
    q = (pts @ m[:, :2].T + m[:, 2]) / scale_out
    return q[:, 0].min(), q[:, 1].min(), q[:, 0].max(), q[:, 1].max()


def estimate_skew(gray, scale, max_angle=6.0):
    """Slant of the lines of text in degrees (counterclockwise rotation that straightens them); 0 if no clear
    orientation can be seen. The angle is sought at which the projection of the lines is sharpest
    (lines and gaps between them alternate most clearly)."""
    f = min(1.0, 1.5 / scale)                          # ~108 dpi are enough
    small = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    ink = (normalize_background(small) < 160).astype(np.uint8)
    if ink.mean() < 0.002:
        return 0.0
    h, w = ink.shape
    cache = {}

    def sharpness(a):
        if a not in cache:
            m = cv2.getRotationMatrix2D((w / 2, h / 2), a, 1.0)
            r = cv2.warpAffine(ink, m, (w, h), flags=cv2.INTER_NEAREST, borderValue=0)
            prof = r.sum(axis=1, dtype=np.float64)
            cache[a] = float(np.sum(np.diff(prof) ** 2))
        return cache[a]
    best = max(np.arange(-max_angle, max_angle + 1e-6, 0.5), key=lambda a: sharpness(round(float(a), 2)))
    best = max(np.arange(best - 0.5, best + 0.5 + 1e-6, 0.1), key=lambda a: sharpness(round(float(a), 2)))
    best = round(float(best), 2)
    # only if the lines are clearly sharper than without rotation (diagrams, photos: no clear orientation)
    return best if sharpness(best) > 1.15 * sharpness(0.0) else 0.0


def _ocr_upright(gray, scale, mask, pool, threads, fast=False, report=None, images=None, fraktur_out=None,
                 fraktur_mode="auto", short=False):
    """images, fraktur_out: see _reread_regions. fraktur_mode: "auto": second reading for Fraktur if the script detection (OSD)
    reports Fraktur on a suspicious page; "always": on every page (the better reading counts, for Fraktur that the
    detection overlooks); "off": never. short: shortened reading (see STAGE1)."""
    pimg = PageImage(None, scale, mask)
    report = report or (lambda *a, **k: None)

    # Stage 1 -----------------------------------------------------------------------------
    weights = {v: x[3] for v, x in enumerate(STAGE1 + ([EXTRA_VARIANT] if EXTRA_VARIANT else []))}
    t0, tz = time.monotonic(), time.perf_counter()
    stage1, words1 = run_stage1(gray, pimg.scale, pool, threads, 0, weights, fast, t0 + STAGE1_DEADLINE, report, short)
    t_stage1 = time.monotonic() - t0
    tz = TIMES.since("s1", tz)
    # Does the page lie sideways or upside down? Only check the orientation (Tesseract OSD) if the result is suspicious, and
    # repeat stage 1 on the rotated image.
    deadline = time.monotonic() + STAGE2_PAGE_DEADLINE   # common deadline of all additional readings of the page
    fraktur = turned = False                            # Fraktur page? (reported by the same OSD as the orientation)
    reported = False                                    # has the OSD itself reported Fraktur?
    old_print = bool(FRAKTUR_LANG) and fraktur_mode == "auto" and maybe_blackletter(words1)
    if suspicious(words1) or old_print:
        report("s1", 0.0, T("checking the orientation"))
        turn, script, script_conf = detect_orientation(gray, pimg.scale, threads, deadline, sure=True)
        if old_print and not suspicious(words1):
            turn = 0                                    # (it lies right: only the script is in question)
        if turn is None and gray.size <= ORIENTATION_MAX_PT2 * pimg.scale ** 2:      # uncertain, as on forms, tables and pages with little text
            turn = _orientation_by_reading(gray, pimg.scale, threads, pool, [w for w in stage1 if w.var == ORIENTATION_READING] or None, deadline)
        tz = TIMES.since("osd", tz)
        reported = script == "Fraktur" and script_conf >= FRAKTUR_CONFIDENCE
        fraktur = bool(FRAKTUR_LANG) and reported
        if turn:
            report("s1", 0.0, T("reading the page again, rotated by {degrees}°", degrees=turn))
            # The repetition takes about as long as the first reading: deadline of the page, but for large pages (plans) at
            # least twice the first reading. If it runs out, the first reading stays.
            now = time.monotonic()
            rot_deadline = min(max(deadline, now + 2 * t_stage1 + ROTATION_RETRY_MIN), now + STAGE1_DEADLINE)
            try:
                stage1_rot, words1_rot = run_stage1(gray, pimg.scale, pool, threads, turn, weights, fast,
                                                    rot_deadline, short=short)
                if quality(words1_rot) > quality(words1):
                    stage1, words1 = stage1_rot, words1_rot
                    turned = True
            except OcrOutOfMemory:
                raise                                  # lack of memory: whole page with half the resolution
            except OcrError:
                pass                                   # deadline passed or the like: the first reading stays
            tz = TIMES.since("s1", tz)
    if fraktur_mode != "auto":                        # setting: check every page or never
        fraktur = fraktur_mode == "always" and bool(FRAKTUR_LANG)
    fraktur = fraktur and not turned                   # second reading for Fraktur only on pages read upright

    # Stage 2: uncertain/overlooked words in further variants -------------------------------
    report("s2", 0.0, T("preparing the second pass"))
    dpi = _cap(MAIN_DPI, gray.shape, pimg.scale)
    f = dpi / 72 / pimg.scale
    base = resize_to(gray, f)
    s = pimg.scale * f
    masked = base.copy()
    # Cover what has been recognized with confidence; words read sideways only if they are valid (two variants can read
    # vertical text the same wrong way round), short invalid readings ("MN" for a matrix digit next to the bracket)
    # are not covered either: the second reading should read them once more
    def settled(w):
        valid = lexicon.is_valid(w.text)
        if w.conf >= CONFIDENT and valid:
            return True
        return (w.support >= 2 and w.conf >= 60 and (w.rot == 0 or valid)
                and (valid or len(lexicon.core_of(w.text)) >= 4))
    whiten(masked, [(w.x0, w.y0, w.x1, w.y1) for w in words1 if settled(w)], s, pad=0.5)
    stage2 = []
    if not fast and has_ink(masked):          # fast mode: no second reading
        norm = normalize_background(masked)
        small_f = 0.35
        jobs = []
        # whole page, scattered text (psm 11): weak contrast/coloured (10) and very large type (13)
        noise = _only_noise(norm)
        if "norm" in STAGE2 and not noise and not short:
            jobs.append(pool.submit(ocr_words_until, deadline, norm, s, 0, 10, 11, (), threads))
        if "small" in STAGE2 and not noise:
            jobs.append(pool.submit(ocr_words_until, deadline, resize_to(norm, small_f), s * small_f, 0, 13, 11, (),
                                    threads))
        # Crops (psm 6), collected in a few Tesseract calls: (image, rotation, variant, offset)
        crops = []
        ink_image = ink_map(masked, s)
        if "vertical" in STAGE2:
            for x0, y0, x1, y1 in vertical_regions(masked, s, ink_image=ink_image):   # vertical text, both directions
                crop = norm[y0:y1, x0:x1]
                crops.append((cv2.rotate(crop, cv2.ROTATE_90_COUNTERCLOCKWISE), 90, 11, (x0, y0)))
                crops.append((cv2.rotate(crop, cv2.ROTATE_90_CLOCKWISE), 270, 12, (x0, y0)))
        if "dark" in STAGE2:
            for x0, y0, x1, y1 in dark_regions(masked, s):               # light text on a dark area
                crop = cv2.normalize(255 - masked[y0:y1, x0:x1], None, 0, 255, cv2.NORM_MINMAX)
                crops.append((crop, 0, 20, (x0, y0)))
        if "ink" in STAGE2:
            for x0, y0, x1, y1 in ink_regions(masked, s, ink_image=ink_image):   # read overlooked blocks one by one
                crops.append((masked[y0:y1, x0:x1], 0, 21, (x0, y0)))
        # Read short words that were read sideways once more upright (Tesseract likes to combine a matrix column "1 2 0 0 2" into a
        # vertical "line" and reads "MN", "©")
        H, W = base.shape[:2]
        upright_page = (sum(len(w.text) for w in words1 if w.rot == 0)
                        > 2 * sum(len(w.text) for w in words1 if w.rot != 0))
        for w in words1 if upright_page else []:          # (not on pages lying sideways)
            if w.rot in (90, 270) and len(lexicon.core_of(w.text)) <= 3:
                m = 0.4 * max(w.x1 - w.x0, w.y1 - w.y0)
                x0, y0 = max(0, int((w.x0 - m) * s)), max(0, int((w.y0 - m) * s))
                x1, y1 = min(W, int((w.x1 + m) * s)), min(H, int((w.y1 + m) * s))
                if x1 - x0 > 4 and y1 - y0 > 4:
                    crops.append((base[y0:y1, x0:x1], 0, 22, (x0, y0)))
        # Groups (distributed in turn), CROP_BATCH crops each in one call; the words come in the same order as with one call
        # per group (the voting decides ties by the order)
        n_groups = max(1, -(-len(crops) // CROP_SPREAD))
        crops = [c for k in range(n_groups) for c in crops[k::n_groups]]
        for k in range(0, len(crops), CROP_BATCH):
            jobs.append(pool.submit(ocr_words_batch, crops[k:k + CROP_BATCH], s, 6, threads, STAGE2_TIMEOUT,
                                    deadline))
        for v in (10, 11, 12, 13, 20, 21, 22):
            weights[v] = 0.9
        raw2 = []
        for k, j in enumerate(jobs, 1):
            try:
                raw2.extend(j.result())
            except OcrError:
                pass
            report("s2", 0.85 * k / len(jobs), T("Second pass: {k} of {n} jobs done", k=k, n=len(jobs)))
        numbers = [w for w in words1 + raw2 if w.rot == 0 and _SHORT_NUMBER.fullmatch(w.text)]
        stage2 = [w for w in raw2 if good_extra_word(w) or _number_in_row(w, numbers)]
    words = vote(stage1 + dedupe(stage2), weights) if stage2 else words1
    tz = TIMES.since("s2", tz)
    report("s2", 0.9, T("checking numbers and word spacing"))
    words = split_spaced(words, gray, pimg.scale, pool, threads, deadline)
    page_h, page_w = (d / pimg.scale for d in gray.shape[:2])
    words = postprocess(plausible(words, page_w, page_h, pimg.mask, gray, pimg.scale), _space_in(gray, pimg.scale))
    restore_separators(words, gray, pimg.scale)
    tz = TIMES.since("post", tz)
    words = _reread_regions(words, gray, pimg.scale, pimg.mask, images, fraktur, threads, report, fraktur_out,
                                mix=fraktur and not reported,
                                check=fraktur_mode == "auto" and not (turned or fast), deadline=deadline)
    TIMES.since("regions", tz)
    weights[FRAKTUR_VAR] = weights[UNWARPED_VAR] = 1.0
    return words, weights


_HISTORICAL = str.maketrans({"ſ": "s", "ꝛ": "r", "⸗": "-"})
_UMLAUT = {"a": "ä", "o": "ö", "u": "ü", "A": "Ä", "O": "Ö", "U": "Ü"}


def modern(text):
    """Historical characters of the Fraktur models into today's (for searching and copying): ſ -> s, ꝛ -> r, ⸗ -> -,
    a/o/u with an e above (aͤ) -> ä/ö/ü."""
    text = re.sub("([aouAOU])ͤ", lambda m: _UMLAUT[m.group(1)], text.translate(_HISTORICAL))
    return text.replace("ͤ", "")


def _read_region(gray, scale, rect, k, lang, var, threads, deadline=None):
    """Read the crop rect (pt) in recognition resolution (psm 3); k != 1: unwarped vertically by 1/k
    (k = height/width of a pixel on the page). deadline: deadline of the page. -> words in page coordinates."""
    H, W = gray.shape[:2]
    x0, y0 = max(0, int(rect[0] * scale)), max(0, int(rect[1] * scale))
    x1, y1 = min(W, int(np.ceil(rect[2] * scale))), min(H, int(np.ceil(rect[3] * scale)))
    if x1 - x0 < 8 or y1 - y0 < 8:
        return []
    crop = gray[y0:y1, x0:x1]
    fx = _cap(MAIN_DPI, crop.shape, scale) / 72 / scale
    fy = fx / k
    size = (max(1, round(crop.shape[1] * fx)), max(1, round(crop.shape[0] * fy)))
    img = cv2.resize(crop, size, interpolation=cv2.INTER_AREA if min(fx, fy) < 1 else cv2.INTER_CUBIC)
    limit = STAGE1_CALL_BASE + STAGE1_CALL_PER_MP * img.size / 1e6
    ws = _ocr_words_by(deadline, limit, img, scale * fx, 0, var, 3, (), threads, (0, 0), lang)
    ox, oy = x0 / scale, y0 / scale
    for w in ws:                       # vertically back to the stretched position on the page
        w.x0, w.y0, w.x1, w.y1 = ox + w.x0, oy + w.y0 * k, ox + w.x1, oy + w.y1 * k
        if w.lbox:
            w.lbox = (ox + w.lbox[0], oy + w.lbox[1] * k, ox + w.lbox[2], oy + w.lbox[3] * k)
    return ws


def _reread_regions(words, gray, scale, mask, images, fraktur, threads, report, fraktur_out=None, mix=False,
                        check=False, deadline=None):
    """Read regions again deliberately and for each region keep the reading with more certain, valid text
    (quality; in case of a tie the present one stays):
    - stretched images (pixels not square on the page, such as a book scan inserted into a slide with distortion)
    also unwarped, because Tesseract reads distorted letters badly. Images with naturally rectangular pixels
    (fax) are displayed correctly on the page; there the present reading wins.
    - on Fraktur pages (fraktur) every large image, without large images the whole page, with the Fraktur model.
    images: [(rectangle in pt, stretch)] of the large images (PageImage.images) or None if the page was read rotated or
    straightened (then only the second reading for Fraktur of the whole page). fraktur_out: list to which the regions taken
    over with the Fraktur model are appended. mix: also try the Fraktur model and deu together, for pages
    that the script detection has not reported as Fraktur (setting "always"): there, blackletter is mostly mixed
    with roman type or typewriting (document from 1938: 63 % with the Fraktur model alone, 72 % together). For
    reported Fraktur the model stays alone (together, the rating chose the worse reading there more often:
    development slide 92.6 % -> 90.4 %).
    check: also try images that were read badly on pages that were not reported (badly_read); the script detection often
    overlooks blackletter in images, and the better reading counts anyway.
    deadline: deadline of the additional readings of this page; after that the present reading stays."""
    lang_f = FRAKTUR_LANG if fraktur else None
    page_w, page_h = gray.shape[1] / scale, gray.shape[0] / scale

    def inside(w, r):
        cx, cy = (w.x0 + w.x1) / 2, (w.y0 + w.y1) / 2
        return r[0] <= cx <= r[2] and r[1] <= cy <= r[3]

    def badly_read(r):
        ws = [w for w in words if inside(w, r)]
        chars_ = sum(len(w.text) for w in ws)
        return chars_ >= FRAKTUR_CHECK_CHARS and quality(ws) < FRAKTUR_CHECK_SHARE * chars_
    check = check and bool(FRAKTUR_LANG) and not lang_f
    foreign = {tuple(r) for r, _ in (images or []) if check and badly_read(r)}   # images for this trial
    regions = [(r, k) for r, k in (images or []) if lang_f or max(k, 1 / k) > STRETCHED or tuple(r) in foreign]
    # whole page: without known images (read rotated) or if the OSD itself has reported Fraktur; not with the setting
    # "always" on pages without large images (there is only real text there, and reading would only cost time)
    if lang_f and not images and (images is None or not mix):
        regions = [((0, 0, page_w, page_h), 1.0)]
    for rect, k in regions:
        stretched = max(k, 1 / k) > STRETCHED
        kf = k if stretched else 1.0
        lang_r = FRAKTUR_LANG if tuple(rect) in foreign else lang_f
        tries = (([(LANG, k, UNWARPED_VAR)] if stretched else []) + ([(lang_r, kf, FRAKTUR_VAR)] if lang_r else [])
                 + ([(f"{lang_r}+{LANG}", kf, FRAKTUR_VAR)] if lang_r and (mix or tuple(rect) in foreign) else []))
        best, best_q, best_var = None, quality([w for w in words if inside(w, rect)]), None
        for lang, kk, var in tries:
            report("s2", 0.92, T("reading blackletter" if var == FRAKTUR_VAR else "reading a distorted image rectified"))
            try:
                ws = _read_region(gray, scale, rect, kk, lang, var, threads, deadline)
            except OcrOutOfMemory:
                raise
            except OcrError:
                continue
            ws = plausible(ws, page_w, page_h, mask, gray, scale)
            if var == FRAKTUR_VAR:     # the post-processing is tuned to reading errors of deu; on the
                for w in ws:           # Fraktur reading it costs words (development set: 89.8 % -> 87.3 %)
                    w.text = modern(w.text)
            else:
                ws = postprocess(ws)
            ws = [w for w in ws if inside(w, rect)]
            q = quality(ws)
            if q > best_q:
                best, best_q, best_var = ws, q, var
        if best is not None:
            words = [w for w in words if not inside(w, rect)] + best
            if best_var == FRAKTUR_VAR and fraktur_out is not None:
                fraktur_out.append(_Trial(rect) if tuple(rect) in foreign else tuple(rect))
    return words


class _Trial(tuple):
    """Rectangle of an image that was only read with the Fraktur model as a trial (read badly, not reported as Fraktur by the script
    detection) and did better that way. This does not say whether it really contains Fraktur, see
    _fraktur_without_paddle."""


def _dark_background(crop):
    """Light text on a dark background? Decided by the edge of the crop (there is almost only background there)."""
    border = np.concatenate([crop[0], crop[-1], crop[:, 0], crop[:, -1]])
    return float(np.median(border)) < (int(crop.min()) + int(crop.max())) / 2


def _ink_groups(gray, scale, w):
    """Groups of characters of a horizontal word from the image: [(x0, x1 in pt, with minus?)], height of the type in pt.
    Characters closer together than half the height of the type form a group. A minus sign (flat, at half
    the height of a digit) belongs to the following number ("0 −1 −2" in a matrix: three groups)."""
    x0, y0 = max(0, int(w.x0 * scale)), max(0, int(w.y0 * scale))
    crop = gray[y0:int(w.y1 * scale) + 1, x0:int(w.x1 * scale) + 1]
    if crop.size == 0 or crop.shape[0] < 4 or int(crop.max()) - int(crop.min()) < 60:
        return [], 0
    mid = (int(crop.min()) + int(crop.max())) // 2
    # text = the pixels that stand out from the background: dark ones on light, light ones on dark (dark slides)
    ink = (crop > mid if _dark_background(crop) else crop < mid).astype(np.uint8)
    if ink.mean() > 0.5:
        return [], 0                                   # no clear background (part of an image, for example)
    n, lab, st, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    if n < 3:
        return [], 0
    # Parts of a character that lie above each other (dot of an i; digits that break at thin connections, such as the "5"
    # in LaTeX type) count as one character; otherwise the estimated height of the type is halved
    glyphs = []
    for x, y, cw, ch in sorted(tuple(int(v) for v in r[:4]) for r in st[1:]):
        if glyphs:
            gx, gy, gw, gh = glyphs[-1]
            if min(gx + gw, x + cw) - max(gx, x) >= 0.5 * min(cw, gw):
                x1, y1 = max(gx + gw, x + cw), max(gy + gh, y + ch)
                glyphs[-1] = (min(gx, x), min(gy, y), x1 - min(gx, x), y1 - min(gy, y))
                continue
        glyphs.append((x, y, cw, ch))
    hs = np.array([g[3] for g in glyphs])
    h = float(np.median(hs[hs >= 0.3 * hs.max()]))
    body = [g for g in glyphs if 0.6 * h <= g[3] <= 1.4 * h]
    top = float(np.median([g[1] for g in body])) if body else 0.0
    bottom = float(np.median([g[1] + g[3] for g in body])) if body else float(crop.shape[0])
    runs, minus = [], None
    for x, y, cw, ch in glyphs:
        if (ch <= 0.25 * h and 0.3 * h <= cw <= 1.5 * h
                and top + 0.3 * (bottom - top) <= y + ch / 2 <= top + 0.75 * (bottom - top)):
            minus = (x, x + cw)                        # minus/hyphen: belongs to the following character
            continue
        if not 0.25 * h <= ch <= 1.8 * h:
            continue
        start, signed = x, False
        if minus and 0 <= x - minus[1] <= 0.6 * h:
            start, signed = minus[0], True
        minus = None
        # a hyphen close behind a number ("10-12") connects, a minus with a distance starts a number
        if runs and start - runs[-1][1] < (0.2 * h if signed else 0.5 * h):
            runs[-1][1] = max(runs[-1][1], x + cw)
        else:
            runs.append([start, x + cw, signed])
    # gaps with small characters in them (point, comma: "10.12.2025") connect the groups
    cols = ink.any(axis=0)
    merged = []
    for r in runs:
        if merged and not r[2] and cols[merged[-1][1]:r[0]].any():
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    return [((x0 + a) / scale, (x0 + b) / scale, s) for a, b, s in merged], h / scale


_JUNK_PIECE = set("[](){}|„“”‚‘’'\",.;:")
_NUMERIC_ROW = re.compile(r"[\d\-–—−_+.,\[\](){}|„“”‚‘’'\"!:;]+")  # row of numbers/matrix (without letters)


def split_spaced(words, gray, scale, pool, threads, deadline=None):
    """Separates "words" of numbers whose digits are far apart: Tesseract likes to read a row of a matrix or table
    "0 0 0 0 0" as one word "00000]". If the number of characters matches the groups of characters in the image and the reading
    is certain, it is separated character by character, otherwise every group is read once more by itself.
    Brackets and quotation marks are dropped in the process."""
    out, reread = [], []
    for w in words:
        numeric = _NUMERIC_ROW.fullmatch(w.text) and sum(c.isdigit() for c in w.text) >= 2
        groups, h = _ink_groups(gray, scale, w) if w.rot == 0 and numeric else ([], 0)
        text = next((t for t in (w.text, w.text.strip(lexicon.EDGE_PUNCT), w.text.strip("[](){}|"))
                     if len(t) == len(groups)), None)
        if text:                    # bracket/punctuation at the edge does not count for the gaps
            core = [g for c, g in zip(text, groups) if c not in _JUNK_PIECE]
        else:                       # narrow remains at the edge (bracket, comma) likewise
            core = [g for g in groups]
            while core and core[-1][1] - core[-1][0] < 0.3 * h:
                core.pop()
            while core and core[0][1] - core[0][0] < 0.3 * h:
                core.pop(0)
            groups = core
        # separated only where the gaps are as large as a digit (less is enough before a minus, which in formulas
        # is placed a small distance before the number)
        gaps = [(b[0] - a[1], 0.2 * h if b[2] else h) for a, b in zip(core, core[1:])]
        if (len(core) < 2 or any(g < need for g, need in gaps)
                or (len(core) == 2 and not core[1][2] and gaps[0][0] < 1.5 * h)):
            out.append(w)
            continue
        if text and w.conf >= 60:
            for k, (c, (gx0, gx1, _)) in enumerate(zip(text, groups)):
                if c not in _JUNK_PIECE:
                    out.append(Word(c, w.conf, gx0, w.y0, gx1, w.y1, w.rot, w.var, w.line, w.lbox,
                                    w.order + (k,) if w.order is not None else None, w.support))
        else:                       # (uncertain reading: read the parts one by one instead of inheriting their uncertainty)
            reread.append((w, core))
    if reread:                                         # read groups once more one by one (in a batch)
        f = MAIN_DPI / 72 / scale
        imgs, owners = [], []
        for n, (w, groups) in enumerate(reread):
            pad = 0.2 * (w.y1 - w.y0)
            for k, (gx0, gx1, _) in enumerate(groups):
                x0, y0 = max(0, int((gx0 - pad) * scale)), max(0, int((w.y0 - pad) * scale))
                crop = gray[y0:int((w.y1 + pad) * scale) + 1, x0:int((gx1 + pad) * scale) + 1]
                if crop.size:
                    if crop.shape[0] > 1 and crop.shape[1] > 1 and _dark_background(crop):
                        crop = 255 - crop                      # light text: invert it for Tesseract
                    imgs.append(resize_to(crop, f))     # (without a white border: psm 7 would then read a single "1" as ")")
                    owners.append((n, k, gx0, gx1))
        try:
            results = read_batch(imgs, MAIN_DPI, 7, threads, STAGE2_TIMEOUT, deadline)
        except OcrError:                               # Tesseract error, for example: nothing read once more
            results = [None] * len(imgs)
        pieces, failed = [[] for _ in reread], set()
        for lines, (n, k, gx0, gx1) in zip(results, owners):
            if lines is None:
                failed.add(n)
                continue
            text = "".join(t for _, ws in lines for t, *_ in ws).strip()
            conf = min((c for _, ws in lines for _, c, *_ in ws), default=0)
            if text and not all(c in _JUNK_PIECE for c in text):
                w = reread[n][0]
                pieces[n].append(Word(text, conf, gx0, w.y0, gx1, w.y1, w.rot, w.var, w.line, w.lbox,
                                      w.order + (k,) if w.order is not None else None, w.support))
        # If the second reading fails (time limit) or gives nothing at all, the original reading stays: a failed
        # additional reading must not remove a recognized word without replacement.
        for n, (w, groups) in enumerate(reread):
            out.extend(pieces[n] if pieces[n] and n not in failed else [w])
    return out


def _extractable(code):
    """Does the character give real text? If the PDF lacks the mapping glyph -> Unicode, extraction only returns
    replacements (U+FFFD, control characters, private codes); such text has to be read by OCR."""
    return code >= 0x20 and code != 0xFFFD and not 0xE000 <= code <= 0xF8FF


TEXT_AND_LINES = {"fill-text", "stroke-text", "ignore-text", "fill-path", "stroke-path"}     # kinds of page.get_bboxlog()
SMALL_BOXES = 40              # more boxes of less than 8 pt: some programs draw letters as pixels


def nothing_to_read(page):
    """Does the page show nothing but real text and straight lines? Then it need not even be drawn. Images, drawings, handwriting as an annotation,
    colour gradients and text whose characters are unknown (_extractable) make it a normal page. What lies outside the page does not count
    (printer's marks)."""
    page_x0, page_y0, page_x1, page_y1 = page.rect

    def outside(x0, y0, x1, y1):
        return x1 < page_x0 or y1 < page_y0 or x0 > page_x1 or y0 > page_y1
    kinds = collections.Counter(kind for kind, box, *_ in page.get_bboxlog() if not outside(*box))
    paths = kinds["fill-path"] + kinds["stroke-path"]
    if not TEXT_AND_LINES.issuperset(kinds) or paths > 2000:
        return False
    for t in page.get_texttrace():
        if t.get("type") != 3 and t.get("opacity", 1) > 0:
            for c in t["chars"]:
                x0, y0, x1, y1 = c[3]
                if not chr(c[0]).isspace() and (not _extractable(c[0]) or x1 <= x0 or y1 <= y0) and not outside(*c[3]):
                    return False
    small = 0
    for drawing in page.get_cdrawings() if paths else ():
        for item in drawing["items"]:
            if item[0] == "re":
                x0, y0, x1, y1 = item[1]
                small += abs(x1 - x0) < 8 and abs(y1 - y0) < 8 and not outside(*item[1])
            elif item[0] != "l" or min(abs(item[1][0] - item[2][0]), abs(item[1][1] - item[2][1])) > 0.5:
                xs, ys = zip(*(p for p in item[1:] if isinstance(p, tuple) and len(p) == 2)) if item[0] in ("l", "c") else ((page_x0, page_x1), (page_y0, page_y1))
                if not outside(min(xs), min(ys), max(xs), max(ys)):
                    return False
    return small <= SMALL_BOXES


def _render_dpi(page):
    """Raster resolution of the page: scans in their native resolution (100–600 dpi; enlarging them later with OpenCV
    gives better OCR than rendering directly), otherwise MAIN_DPI; large formats limited."""
    area = page.rect.width * page.rect.height
    native = None
    for info in page.get_image_info():
        r = pymupdf.Rect(info["bbox"]) & page.rect
        if r.is_empty or r.get_area() < 0.5 * area:
            continue
        dpi = 72 * ((info["width"] * info["height"]) / (r.width * r.height)) ** 0.5
        native = max(native or 0, dpi)
    dpi = min(max(native, 100), 600) if native else MAIN_DPI
    area = page.rect.width * page.rect.height / 72 ** 2                # area in square inches
    return min(dpi, (RENDER_MPIXELS * 1e6 / max(area, 1e-6)) ** 0.5)  # limit the memory for A0 plans


def render_page(page, dpi=None):
    """Renders the page (set to rotation 0) in the resolution of _render_dpi (or dpi)."""
    zoom = (dpi or _render_dpi(page)) / 72
    matrix = pymupdf.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=matrix, colorspace=pymupdf.csRGB, alpha=False)
    rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).copy()
    scale = pix.width / page.rect.width
    # Visible real text is covered before reading: only characters that show something (no spaces!).
    # Exception: single characters below an image that is drawn later are invisible; covering them would cut out
    # text in the image ("BGB" -> "GB" below a stray comma)
    mask, hidden = [], []          # hidden: character boxes below an image that is drawn later
    covers = _image_draws(page)
    for t in page.get_texttrace():
        if t.get("type") == 3 or t.get("opacity", 1) <= 0:
            continue
        seqno = t.get("seqno")
        later = [r for i, r in covers if i > seqno] if seqno is not None else []
        for c in t["chars"]:
            if not chr(c[0]).isspace() and c[3][2] > c[3][0] and c[3][3] > c[3][1] and _extractable(c[0]):
                box = pymupdf.Rect(c[3])
                covered = any((box & r).get_area() >= 0.9 * box.get_area() for r in later)
                (hidden if covered else mask).append(tuple(c[3]))
    if len(hidden) > HIDDEN_MAX_CHARS:                 # whole text layer below a scan: stays covered
        mask += hidden
    elif hidden:
        mask += [b for b, gone in zip(hidden, _invisible(page, hidden, rgb, matrix)) if not gone]
    return PageImage(rgb, scale, mask, images=_big_images(page))


HIDDEN_MAX_CHARS = 20         # render_page uncovers at most this many characters below images per page: more is a
                              # text layer below a scan (older OCR, "text under image", also divided into strips);
                              # if it were uncovered, it would be in the PDF twice next to the new recognition


def _image_draws(page):
    """Images in drawing order: [(number in the drawing order = seqno of the texts, rectangle in pt)]."""
    try:
        return [(i, pymupdf.Rect(r)) for i, (kind, r) in enumerate(page.get_bboxlog())
                if kind in ("fill-image", "fill-imgmask")]
    except Exception:                                  # noqa: BLE001 – without a drawing order: cover everything as before
        return []


def _invisible(page, boxes, rgb, matrix):
    """Which character boxes (pt) show nothing on the rendered page? Compared with the same page without text
    (removed in a copy): if the crop looks the same, the character is hidden. Semi-transparent images above
    let it shine through; then it stays visible. -> [bool]"""
    try:
        copy = pymupdf.open()
        copy.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
        bare = copy[0]
        bare.add_redact_annot(bare.rect, fill=False)
        bare.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
        # render the whole page: a crop rasterizes embedded images slightly differently (striped patterns)
        pix = bare.get_pixmap(matrix=matrix, colorspace=pymupdf.csRGB, alpha=False)
        other = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
        if other.shape != rgb.shape:
            return [False] * len(boxes)
        out = []
        for b in boxes:
            x0, y0 = max(0, int(b[0] * matrix.a)), max(0, int(b[1] * matrix.d))
            x1, y1 = int(np.ceil(b[2] * matrix.a)), int(np.ceil(b[3] * matrix.d))
            diff = np.abs(rgb[y0:y1, x0:x1].astype(np.int16) - other[y0:y1, x0:x1].astype(np.int16))
            out.append(diff.size > 0 and float((diff.max(axis=2) > 40).mean()) < 0.01)
        return out
    except Exception:                                  # noqa: BLE001 – if in doubt, cover as before
        return [False] * len(boxes)


def _big_images(page):
    """Large images of the page: [(rectangle in pt, stretch)], stretch = height/width of a pixel on the page
    (1 for images inserted with a rotation, which are not unwarped)."""
    out = []
    try:
        infos = page.get_image_info()
    except Exception:                                  # noqa: BLE001 – broken image references: no regions
        return out
    area = page.rect.get_area()
    for b in infos:
        r = pymupdf.Rect(b["bbox"]) & page.rect
        if r.is_empty or r.get_area() < IMAGE_SHARE * area or not b.get("width") or not b.get("height"):
            continue
        a, bb, c, d = b["transform"][:4]
        k = 1.0
        if abs(bb) < 1e-6 * abs(a) and abs(c) < 1e-6 * abs(d) and a and d:   # inserted parallel to the axes
            k = (abs(d) / b["height"]) / (abs(a) / b["width"])
        out.append((tuple(r), k))
    return out


# --------------------------------------------------------------------------------------------
# Write the text layer
# --------------------------------------------------------------------------------------------

GLYPHLESS_TTF = HERE / "glyphless.ttf"     # invisible font from Tesseract (pdf.ttf)
TO_UNICODE = b"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /Adobe-Identity-UCS def
/CMapType 2 def
1 begincodespacerange
<0000> <FFFF>
endcodespacerange
1 beginbfrange
<0000> <FFFF> <0000>
endbfrange
endcmap
CMapName currentdict /CMap defineresource pop
end
end
"""


def _new_stream(doc, data, obj="<<>>"):
    x = doc.get_new_xref()
    doc.update_object(x, obj)
    doc.update_stream(x, data, compress=True)
    return x


def add_text_font(doc):
    """Creates the "GlyphLessFont" (like Tesseract/OCRmyPDF): every character code = Unicode value,
    every character 0.5 em wide and invisible. This makes copying and searching reliable."""
    ttf = GLYPHLESS_TTF.read_bytes()
    ff = _new_stream(doc, ttf)
    doc.xref_set_key(ff, "Length1", str(len(ttf)))
    fd = doc.get_new_xref()
    doc.update_object(fd, f"<< /Type /FontDescriptor /FontName /GlyphLessFont /Flags 5 /FontBBox [0 0 500 1000] "
                          f"/ItalicAngle 0 /Ascent 1000 /Descent 0 /CapHeight 1000 /StemV 80 /FontFile2 {ff} 0 R >>")
    c2g = _new_stream(doc, bytes([0, 1]) * 65536)
    cid = doc.get_new_xref()
    doc.update_object(cid, f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /GlyphLessFont "
                           f"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
                           f"/FontDescriptor {fd} 0 R /CIDToGIDMap {c2g} 0 R /DW 500 >>")
    tu = _new_stream(doc, TO_UNICODE)
    t0 = doc.get_new_xref()
    doc.update_object(t0, f"<< /Type /Font /Subtype /Type0 /BaseFont /GlyphLessFont /Encoding /Identity-H "
                          f"/DescendantFonts [{cid} 0 R] /ToUnicode {tu} 0 R >>")
    return t0


def _ref(val):
    return int(val.split()[0])


def _add_font_resource(doc, page_xref, name, font_xref):
    """Enters the font into the resources of the page object (also with inherited/indirect resources)."""
    kind, val = doc.xref_get_key(page_xref, "Resources")
    if kind == "xref":
        res = _ref(val)
    else:
        src = val if kind == "dict" else None
        node = page_xref
        while src is None:                      # look for inherited resources at the parent node
            t, parent = doc.xref_get_key(node, "Parent")
            if t != "xref":
                src = "<<>>"
                break
            node = _ref(parent)
            t, v = doc.xref_get_key(node, "Resources")
            if t == "xref":
                src = doc.xref_object(_ref(v), compressed=True)
            elif t == "dict":
                src = v
        res = doc.get_new_xref()
        doc.update_object(res, src)
        doc.xref_set_key(page_xref, "Resources", f"{res} 0 R")
    t, v = doc.xref_get_key(res, "Font")
    if t == "xref":
        doc.xref_set_key(_ref(v), name, f"{font_xref} 0 R")
    elif t == "dict":
        doc.xref_set_key(res, f"Font/{name}", f"{font_xref} 0 R")
    else:
        doc.xref_set_key(res, "Font", f"<< /{name} {font_xref} 0 R >>")


def _content_streams(doc, page_xref):
    """Numbers of the content streams of the page object, without loading the page"""
    kind, val = doc.xref_get_key(page_xref, "Contents")
    if kind == "xref" and not doc.xref_is_stream(_ref(val)):
        val = doc.xref_object(_ref(val), compressed=True)          # an array as an object of its own
    return [int(x) for x in re.findall(r"(\d+) \d+ R", val)]


def _same_line(a, b):
    """Is b directly behind a on the same line in reading direction? (-> space in between)"""
    if a.rot != b.rot:
        return False
    if a.rot in (0, 180):
        ov = min(a.y1, b.y1) - max(a.y0, b.y0)
        return ov >= 0.5 * min(a.y1 - a.y0, b.y1 - b.y0) and (b.x0 >= a.x0 if a.rot == 0 else b.x1 <= a.x1)
    ov = min(a.x1, b.x1) - max(a.x0, b.x0)
    return ov >= 0.5 * min(a.x1 - a.x0, b.x1 - b.x0) and (b.y0 >= a.y0 if a.rot == 270 else b.y1 <= a.y1)


def _hyphenated(a, b):
    """Is a the first part of a word that goes on with b on the next line? Then no space follows, otherwise PDF programs do not join the two and
    do not find the word when searching"""
    return len(a.text) > 2 and a.text[-1] in "-\u2010\u00ad" and a.text[-2].isalpha() and b.text[:1].islower() and a.rot == b.rot and not _same_line(a, b)


_DIR = {0: ((1, 0), (0, -1)), 90: ((0, -1), (-1, 0)), 180: ((-1, 0), (0, 1)), 270: ((0, 1), (1, 0))}


def assign_lines(words):
    """Combines words with the same reading direction that overlap across it into visible lines and gives all
    words of a line the same line box (common baseline and size), so that lines stay together when copying,
    even if their words come from different variants."""
    def across(w):
        return (w.y0, w.y1) if w.rot in (0, 180) else (w.x0, w.x1)
    # Recognized formulas keep their position: their words are as high as the whole formula (fraction, vector) and would otherwise
    # get into the line of another formula next to it, onto its baseline (notebook: two formulas side by side)
    for w in words:
        if w.var == FORMULA_VAR:
            w.lbox = (w.x0, w.y0, w.x1, w.y1)
    words = [w for w in words if w.var != FORMULA_VAR]
    groups = []
    for w in sorted(words, key=lambda w: (w.rot, sum(across(w)))):
        a0, a1 = across(w)
        for g in groups:
            if g["rot"] != w.rot:
                continue
            m0, m1 = g["core"]
            ov = min(a1, m1) - max(a0, m0)
            if ov >= 0.6 * min(a1 - a0, m1 - m0):
                g["words"].append(w)
                break
        else:
            groups.append({"rot": w.rot, "core": (a0, a1), "words": [w]})
    for g in groups:
        ws = g["words"]
        spans = sorted(across(w)[1] - across(w)[0] for w in ws)
        med = spans[len(spans) // 2]
        main = [w for w in ws if across(w)[1] - across(w)[0] <= 1.6 * med] or ws   # do not count outliers (symbols)
        lo, hi = min(across(w)[0] for w in main), max(across(w)[1] for w in main)
        for w in ws:
            if w.rot in (0, 180):
                w.lbox = (w.x0, lo, w.x1, hi)
            else:
                w.lbox = (lo, w.y0, hi, w.y1)


def insert_words(page, words, font_xref, copy=None, first=True):
    """Writes the words as invisible text (render mode 3) into the page content.
    Every word gets its own text matrix: exact position, reading direction and width;
    words of a line share baseline and type size, with real spaces in between.
    copy: write into the same page of this document (see process_pdf) instead of into the page itself; first: not for a second block of words there.
    -> has anything been written?"""
    try:
        words = word_order.text_layer_order(words)
    except Exception:                                      # noqa: BLE001 – better in a poorer order than without text
        if STRICT:
            raise
        words = reading_order(words)
    if not words:
        return False
    assign_lines(words)
    inv = ~page.transformation_matrix          # PyMuPDF coordinates -> PDF coordinates
    ops = ["q", "BT", "3 Tr"]
    for k, w in enumerate(words):
        text = "".join(c for c in w.text if ord(c) < 0x10000)
        if not text:
            continue
        if k + 1 < len(words) and not _hyphenated(w, words[k + 1]):
            text += " "     # also before a line break, in every reading direction: otherwise closely neighbouring words
                            # stick together (vertical axis label, page lying sideways: "AntwortAntwort")
        if w.rot in (0, 180):
            along, across = w.x1 - w.x0, w.y1 - w.y0
        else:
            along, across = w.y1 - w.y0, w.x1 - w.x0
        if along <= 0 or across <= 0:
            continue
        # origin = start of the baseline in reading direction; the type reaches from there fs "upwards"
        origin = {0: (w.x0, w.y1), 180: (w.x1, w.y0), 90: (w.x1, w.y1), 270: (w.x0, w.y0)}[w.rot]
        fs = across
        if w.lbox:   # height/lower edge of the whole line -> all words of a line on one baseline
            lx0, ly0, lx1, ly1 = w.lbox
            l_fs = ly1 - ly0 if w.rot in (0, 180) else lx1 - lx0
            if across * 0.8 <= l_fs <= max(4 * across, across + 6):
                fs = l_fs
                origin = {0: (w.x0, ly1), 180: (w.x1, ly0), 90: (lx1, w.y1), 270: (lx0, w.y0)}[w.rot]
        (dx, dy), (ux, uy) = _DIR[w.rot]
        o = pymupdf.Point(origin) * inv
        d = pymupdf.Point(dx, dy) * inv - pymupdf.Point(0, 0) * inv
        u = pymupdf.Point(ux, uy) * inv - pymupdf.Point(0, 0) * inv
        n = len(text.rstrip(" "))
        hscale = 100 * along / (n * 0.5 * fs)
        hexs = text.encode("utf-16-be").hex()
        ops.append(f"/FOcr {fs:.3f} Tf {hscale:.3f} Tz {d.x:.5f} {d.y:.5f} {u.x:.5f} {u.y:.5f} {o.x:.3f} {o.y:.3f} Tm <{hexs}> Tj")
    if len(ops) == 3:
        return False
    ops += ["ET", "Q"]
    doc, xref = (page.parent, page.xref) if copy is None else (copy, copy.page_xref(page.number))
    _add_font_resource(doc, xref, "FOcr", font_xref)
    missing_q, missing_Q = page._count_q_balance() if first else (0, 0)        # like page.wrap_contents(), which would load the page in copy
    streams = [_new_stream(doc, b"q\n" * missing_q)] if missing_q else []
    streams += _content_streams(doc, xref)
    streams += [_new_stream(doc, b"\nQ" * missing_Q + b"\n")] if missing_Q else []
    streams.append(_new_stream(doc, "\n".join(ops).encode("ascii")))
    doc.xref_set_key(xref, "Contents", "[" + " ".join(f"{x} 0 R" for x in streams) + "]")
    return True


def dominant_rotation(words):
    """Reading direction (in unrotated page coordinates) that clearly has the most characters.
    This is also the /Rotate value with which the page is displayed upright. None = unclear."""
    chars = collections.Counter()
    for w in words:
        if w.conf >= 70:
            chars[w.rot] += len(w.text)
    total = sum(chars.values())
    if total < 80:
        return None
    rot, n = chars.most_common(1)[0]
    return rot if n >= 0.7 * total else None


# --------------------------------------------------------------------------------------------
# Document
# --------------------------------------------------------------------------------------------

def has_invisible_text(doc):
    return any(t.get("type") == 3 for _, page in readers.good_pages(doc) for t in page.get_texttrace())


def _load_everything(doc):
    """Reads every object of the file once. If one of them is damaged, MuPDF repairs the file at that moment and forgets all changes made so far;
    without this, that could happen as late as when saving, and the finished text layers would be gone. (113 MB: 0.05 s)"""
    pdf = pymupdf._as_pdf_document(doc)                    # (doc.xref_get_key does the same and takes eight times as long)
    for x in range(1, doc.xref_length()):
        try:
            pymupdf.mupdf.pdf_load_object(pdf, x)
        except Exception:                                  # noqa: BLE001 – beyond repair: nobody can read it
            pass


def _open_pdf(path):
    """-> the opened file; OcrError if it cannot be read at all"""
    try:
        doc = pymupdf.open(path)
        if doc.is_pdf and (doc.needs_pass or next(readers.good_pages(doc), None)):
            return doc
        doc.close()
    except OSError:
        raise
    except Exception as e:                                 # noqa: BLE001 – MuPDF knows many ways to reject a file
        if _out_of_memory(e):
            raise
    raise OcrError(T("The file is damaged or not a PDF."))


def _save(doc, path):
    # garbage=2, not 3: level 3 merges identical objects, including identical empty page nodes (partial export from
    # PowerPoint with Acrobat PDFMaker), which are then in the page tree several times; qpdf/pikepdf and strict programs
    # reject the file ("Loop detected in /Pages structure"), browsers display it anyway
    try:
        doc.save(path, garbage=2, deflate=True)
    except Exception as e:                                 # noqa: BLE001
        if isinstance(e, OSError) or _out_of_memory(e):
            raise
        doc.save(path, garbage=0, deflate=True)            # damaged references can break the clean-up


def _lost_pages(path, written):
    """Which of the pages written do not end with the text layer of insert_words in the saved file?"""
    def there(i):
        streams = _content_streams(doc, doc.page_xref(i))
        return bool(streams) and b"/FOcr " in (doc.xref_stream(streams[-1]) or b"")[:60]
    with pymupdf.open(path) as doc:
        return [i for i in sorted(written) if not there(i)]


_SHOW_OPS = {"Tj", "TJ", "'", '"'}


def _strip_content(obj, resources, visited, mode=0, stats=None):
    """Removes text objects (BT…ET) that are only drawn invisibly (render mode 3) from a content stream; form
    XObjects are treated as well. A text object that mixes visible and invisible text is kept completely
    (visible content comes first) and counted."""
    stats = stats if stats is not None else {}
    out, text_obj, in_text, stack = [], [], False, []
    shown = set()                                   # render modes in which text is shown in the text object
    for operands, op in pikepdf.parse_content_stream(obj):
        name = str(op)
        if name == "Tr" and operands:
            try:
                mode = int(operands[0])
            except (TypeError, ValueError):
                pass
        elif name == "q":
            stack.append(mode)
        elif name == "Q" and stack:
            mode = stack.pop()
        if name == "Do" and not in_text and operands and isinstance(operands[0], pikepdf.Name):
            _strip_form(resources, operands[0], mode, visited, stats)
        if in_text:
            text_obj.append((operands, op))
            if name in _SHOW_OPS:
                shown.add(mode == 3)
            if name == "ET":
                in_text = False
                if shown == {True, False}:
                    stats["mixed"] = stats.get("mixed", 0) + 1
                if shown != {True}:                 # only remove purely invisible text objects
                    out.extend(text_obj)
                text_obj = []
        elif name == "BT":
            in_text, text_obj, shown = True, [(operands, op)], set()
        else:
            out.append((operands, op))
    return pikepdf.unparse_content_stream(out)


def _strip_form(resources, name, mode, visited, stats=None):
    try:
        xobj = resources.XObject[name]
    except (AttributeError, KeyError, TypeError):
        return
    if not isinstance(xobj, pikepdf.Stream) or xobj.get("/Subtype") != pikepdf.Name.Form:
        return
    key = xobj.objgen
    if key == (0, 0) or key in visited:
        return
    visited.add(key)
    xobj.write(_strip_content(xobj, xobj.get("/Resources", resources), visited, mode, stats))


def _without_old_layer(src, dst):
    with pikepdf.open(src) as pdf:
        visited, stats = set(), {}
        for page in pdf.pages:
            data = _strip_content(page, page.resources, visited, 0, stats)
            page.obj.Contents = pdf.make_stream(data)
        pdf.save(dst)
    return stats


def strip_old_ocr(src, dst, log):
    """Removes an existing invisible OCR text layer (like "ocrmypdf --mode strip"). If qpdf rejects the file, its page tree is
    rebuilt with PyMuPDF and it is tried once more; this way results of versions up to 2026-11-05 can be read again too,
    whose page tree got merged empty page nodes when saving ("Loop detected in /Pages structure", see
    process_pdf); otherwise the old layer would stay and the text would be in the file twice."""
    try:
        try:
            stats = _without_old_layer(src, dst)
        except Exception:
            new = Path(dst).with_name("page_tree.pdf")
            with pymupdf.open(src) as doc:
                doc.select(list(range(doc.page_count)))      # flat page tree, every node exactly once
                doc.save(new, garbage=2, deflate=True)
            stats = _without_old_layer(new, dst)
        if stats.get("mixed"):
            log("  " + T("WARNING: Visible and invisible text are mixed in {n} places. The old invisible text stays there and may appear twice.", n=stats["mixed"]) + "\n")
        return True
    except Exception as e:   # damaged content stream, for example -> the old layer stays, OCR runs anyway
        log("  " + T("WARNING: The old text layer could not be removed ({error}). Text may appear twice.", error=e) + "\n")
        return False


def _memory():
    """(memory, how much of it is free, what Windows can still promise including the page file) in bytes, otherwise a cautious assumption."""
    if sys.platform == "win32":
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MemoryStatus()
        st.dwLength = ctypes.sizeof(st)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return st.ullTotalPhys, st.ullAvailPhys, st.ullAvailPageFile
    return 8 * 2 ** 30, 4 * 2 ** 30, 8 * 2 ** 30


def _available_memory():
    """Free memory in bytes"""
    return _memory()[1]


def _needed_free(demand, total):
    """This much memory (bytes) has to be free for the reader services to get demand: a third of what other programs use is added, because Windows
    pages out that much without a noticeable pause. Measured 2026-12-25 with a computer of 15 GB (the rest locked), handwriting on the processor: four
    pages in 143, 145 and 144 s with 4.1, 3.5 and 2.6 GB free, otherwise 144 s. Until then the program mostly read without PaddleOCR on such laptops."""
    return max(1.5 * 2 ** 30, (3 * demand - total) / 2)


def _page_file_grows(lacking):
    """Does Windows manage the size of the page file itself (default), and is there space for missing more bytes on its drive? The registry then contains
    "?:\\pagefile.sys" or "D:\\pagefile.sys 0 0", with a fixed size "C:\\pagefile.sys 1024 4096", for example."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management") as k:
            files = [d.split() for d in winreg.QueryValueEx(k, "PagingFiles")[0] if d.strip()]
        self_read = [os.environ.get("SystemDrive", "C:") if d[0][0] == "?" else d[0][:2] for d in files if d[1:] in ([], ["0", "0"])]
        return any(shutil.disk_usage(drive + "\\").free > lacking + 2 ** 30 for drive in self_read)
    except Exception:
        return False


def _memory_lacking(demand, total, free, promised):
    """None if the memory is enough for reader services that need demand bytes, otherwise (free, needed) for the note. If less is free, Windows also has to be able to
    promise the rest. If it manages the page file itself, that grows along (measured with 15 GB, 2.6 of them free: four pages in 216 s when only 1 GB could
    be promised, otherwise in 211 s)."""
    needed = _needed_free(demand, total)
    if free >= demand:
        return None
    if free < needed:
        return free, needed
    return None if promised >= demand or _page_file_grows(demand - promised) else (min(free, promised), demand)


PAGE_BYTES_PER_PIXEL = 30     # peak memory per pixel of the largest working image (colour image, greyscale,
                              # masks, component numbers, variants, Tesseract processes), measured exactly
                              # (Windows job object, A4 to A0, straight and slanted): at most 28 bytes for the
                              # largest image (A0 scan 300 dpi, 120 MP); 30 with a reserve
DESKEW_GROW = 1.2             # the target area when straightening (up to 6°) is up to 20 % larger
MEMORY_FULL = 0.6 * 2 ** 30   # with less free memory than this, Windows constantly moves memory to the drive
PAGE_USUAL = 0.6              # pages that run side by side count with this share of their peak: most need 250 to 400 of the 650 MB planned for A4, and
                              # the peaks do not coincide. With 8 GB free 44 slides take 40 instead of 59 s this way, for 0.3 GB more


def _page_memory(width, height, dpi):
    """Estimated peak memory (bytes) when processing a page (size in pt) rasterized with dpi, which can be calculated in advance
    without rendering the page. The largest working image is the raster itself (scans in native resolution, up to
    600 dpi) or the recognition image (MAIN_DPI, enlarged for scans with a low resolution), including the margin
    for straightening."""
    area = width * height / 72 ** 2                    # square inches
    work = max(area * dpi ** 2, min(area * MAIN_DPI ** 2, MAX_MPIXELS * 1e6))
    return PAGE_BYTES_PER_PIXEL * min(DESKEW_GROW * work, RENDER_MPIXELS * 1e6) + 0.1 * 2 ** 30


def _out_of_memory(e):
    """Error for lack of memory? NumPy: MemoryError; OpenCV ("Insufficient memory") and MuPDF when rendering
    ("malloc (N bytes) failed"): by the message; Tesseract: OcrOutOfMemory (all readings of the page failed for lack of
    memory). Other errors (damaged PDF, for example) are not a lack of memory."""
    if isinstance(e, (MemoryError, OcrOutOfMemory)):
        return True
    return isinstance(e, (cv2.error, RuntimeError, pymupdf.mupdf.FzErrorBase)) and bool(_OOM_TEXT.search(str(e)))


def _release(e):
    """Frees what a caught exception still holds: its traceback refers to the call frames of the failed page and
    so to its (large) page image, which should be gone before the next attempt."""
    traceback.clear_frames(e.__traceback__)
    e.__traceback__ = e.__context__ = e.__cause__ = None
    gc.collect()


def _ocr_page_low_memory(page, rotation, pool, threads, fast, log, i, fraktur="auto"):
    """Emergency for lack of memory: read the page alone and with half the resolution (a quarter of the pixels).
    Only runs if no other page is in progress, because the pixel limits then apply to the whole program."""
    global MAX_MPIXELS, RENDER_MPIXELS
    old = MAX_MPIXELS, RENDER_MPIXELS
    dpi = _render_dpi(page)
    area = page.rect.width * page.rect.height / 72 ** 2
    work = max(area * dpi ** 2, min(area * MAIN_DPI ** 2, MAX_MPIXELS * 1e6))
    RENDER_MPIXELS = min(RENDER_MPIXELS, area * dpi ** 2 / 4e6)
    MAX_MPIXELS = min(MAX_MPIXELS, work / 4e6)
    log("  " + T("WARNING: Not enough memory for page {page}, it is read at half resolution.", page=i + 1) + "\n")
    try:
        pimg = render_page(page)
        pimg.rotation = rotation
        pimg.fraktur_mode = fraktur
        return ocr_page(pimg, pool, threads, fast)[0]
    except Exception as e:                                         # noqa: BLE001
        if _out_of_memory(e):
            raise OcrError(T("Not enough memory for page {page}. Please close other programs and try again.", page=i + 1)) from e
        raise
    finally:
        MAX_MPIXELS, RENDER_MPIXELS = old


class StageTimes:
    """Computing time per stage of a document for the log, to see which stage determines the duration.
    Pages processed in parallel are added up (so the sum can exceed the wall clock time)."""
    NAMES = (("render", "Rendering"), ("s1", "First pass"), ("osd", "Orientation"), ("s2", "Second pass"),
             ("post", "Cleanup"), ("regions", "Blackletter/rectifying"), ("p_wait", "Waiting for PaddleOCR"),
             ("p", "PaddleOCR"), ("formulas", "Formulas"), ("vl", "Handwriting"), ("merge", "Comparing"),
             ("template", "Recurring elements"),
             ("write", "Text layer"),
             ("save", "Saving"))

    def __init__(self):
        self.lock = threading.Lock()
        self.t = collections.Counter()
        self._begin()

    def _begin(self):
        self.pages_without_paddle = self.pages_same = self.pages_text_only = 0
        self.graphics = False                 # PaddleOCR calculates on the graphics unit
        self.free = math.inf                  # the least free main memory in bytes

    def reset(self):
        with self.lock:
            self.t.clear()
            self._begin()

    def add(self, stage, seconds):
        with self.lock:
            self.t[stage] += seconds

    def since(self, stage, t0):
        """Add the time since t0 (time.perf_counter) to the stage; returns the current time (for chains)."""
        now = time.perf_counter()
        self.add(stage, now - t0)
        return now

    def text(self):
        with self.lock:
            parts = [f"{T('PaddleOCR (graphics unit)' if k == 'p' and self.graphics else name)} {self.t[k]:.0f} s" for k, name in self.NAMES if self.t[k] >= 0.5]
        return ", ".join(parts) or "–"


TIMES = StageTimes()       # for the document in progress (process_pdf resets it)


Activity = collections.namedtuple("Activity", "page text share where")
Activity.__doc__ = """A page in progress (PageProgress.state): page number from 1, activity, share of the page 0..1, where: "cpu"
(processor), "gpu" (graphics card) or "waiting" (for a reader service)."""


class PageProgress:
    """Progress of the pages of a run, reported by the threads of the pages (report) and read by the main thread (state). A
    page consists of parts: "s1" main reading, "s2" second reading and checks, and with accuracy "Best" the reader services "p"
    PaddleOCR, "f" formulas and "v" handwriting, in this order; which of them come is fixed at the start of the page (begin). A part that
    is dropped after all (no text on the page, PaddleOCR not worthwhile) is skipped, and the page jumps ahead. How long a part takes
    is averaged from the finished parts of this run (until then from measured values, EXPECTED); the share of a page is the expected
    duration of the finished parts plus the share of the current part, divided by the expected duration of all parts. Within "s1"
    and "s2" the finished steps count (variants, jobs of the second reading); the reader services report nothing in between, so there
    the reading time counts (from "clock" on, not waiting for other pages) in proportion to the expected duration. The share only
    rises, and a page only reaches 100 % when it is finished."""
    EXPECTED = {"s1": 3.0, "s2": 2.0, "f": 8.0, "v": 20.0, "p": 5.0}   # s per part (A4 page, average computer)
    TEXT = {"s1": "First pass", "s2": "Second pass", "f": "Formulas", "v": "Handwriting", "p": "PaddleOCR"}
    SERVICES = ("f", "v", "p")         # parts in a reader service: their duration only counts once it reads the page

    def __init__(self):
        self.lock = threading.Lock()
        self.durations = {t: [] for t in self.EXPECTED}       # measured duration of finished parts
        self.pages = {}

    def _expected(self, part):
        d = self.durations[part][-10:]
        return max(0.05, sum(d) / len(d)) if d else self.EXPECTED[part]

    def begin(self, i, parts):
        now = time.monotonic()
        with self.lock:
            self.pages[i] = dict(parts=list(parts), expected={t: self._expected(t) for t in parts}, part=parts[0],
                                  share=0.0, text=T(self.TEXT[parts[0]]), start=now, clock=False, highest=0.0,
                                  begun=now, paddle=False, where="cpu")

    def for_page(self, i):
        """Report function of a page: report(part, share, text=None, clock=False, where=None)."""
        return lambda part, share=0.0, text=None, clock=False, where=None: self.report(i, part, share, text, clock, where)

    def _measure(self, s, now):
        if s["part"] not in self.SERVICES or s["clock"]:   # (never read, from the cache for example: does not count)
            self.durations[s["part"]].append(now - s["start"])

    def report(self, i, part, share=0.0, text=None, clock=False, where=None):
        """clock=True: from now on a reader service reads this page (before that it waits for it); where: "cpu" or "gpu"."""
        now = time.monotonic()
        with self.lock:
            s = self.pages.get(i)
            if s is None:
                return
            if part != s["part"]:
                self._measure(s, now)
                if part not in s["parts"]:                 # (not announced in advance: behind the current part)
                    s["parts"].insert(s["parts"].index(s["part"]) + 1, part)
                    s["expected"][part] = self._expected(part)
                # (skipped parts before it count as done in state; going back to "s1", a full reading after an error of the
                # service, does not lower the share: it only rises)
                s.update(part=part, start=now, share=0.0, clock=False,
                         where="waiting" if part in self.SERVICES else "cpu")
            if clock:                                        # from now on the time runs (the service reads this page)
                s.update(start=now, clock=True, paddle=True, where=where or "cpu")
            elif where:                                      # (the service is only just starting, for example)
                s["where"] = where
            s["share"] = max(s["share"], min(share, 1.0))
            s["text"] = text or T(self.TEXT[part])

    def end(self, i):
        """Page finished -> (duration in s, read with PaddleOCR?) or None"""
        now = time.monotonic()
        with self.lock:
            s = self.pages.pop(i, None)
            if s is None:
                return None
            self._measure(s, now)
            return now - s["begun"], s["paddle"]

    def state(self):
        """-> (sum of the shares of all running pages, [Activity, …] in the order of the pages)"""
        now = time.monotonic()
        with self.lock:
            total, active_pages = 0.0, []
            for i, s in sorted(self.pages.items()):
                expected, parts = s["expected"], s["parts"]
                share, text = s["share"], s["text"]
                if s["clock"]:
                    t = now - s["start"]
                    x = t / expected[s["part"]]                 # linear, slower towards the end (estimate exceeded)
                    share = max(share, x if x <= 0.9 else 0.9 + 0.09 * (1 - math.exp(-3 * (x - 0.9))))
                    text += f" ({t:.0f} s)"
                k = parts.index(s["part"])
                frac = (sum(expected[t] for t in parts[:k]) + expected[s["part"]] * share) / sum(expected[t] for t in parts)
                s["highest"] = max(s["highest"], min(frac, 0.99))
                total += s["highest"]
                active_pages.append(Activity(i + 1, text, s["highest"], s["where"]))
            return total, active_pages


GIVE_UP_AFTER = 5             # if the first pages all fail, the cause is not one of the pages: the file fails at once


def _process_doc(doc, copy, progress, cancel, auto_rotate, fast=False, log=print, service=None, activity=None,
                 fraktur="auto", formulas=False, vl=None, script=None):
    """Reads the pages of doc and writes the text layers into copy, the same file opened a second time (see process_pdf).
    service: the reader services for accuracy "Best" (otherwise None). progress(finished pages, pages) with
    fractions of running pages; activity([Activity, …]) for the pages in progress.
    A page that cannot be read stays as it is, with a note in the log; only if this happens to every page, its error is raised.
    -> (pages, words, set of the pages that got a text layer)"""
    _aborted.clear()
    threading.Thread(target=lexicon.available, daemon=True).start()   # loads the word lists next to the first page
    n = len(doc)
    cpu = os.cpu_count() or 4
    page_workers = max(1, min(n, cpu // 2))
    threads = max(1, min(4, cpu // (page_workers * 2)))
    # Otherwise OpenCV distributes every image operation to all cores, which next to parallel pages and Tesseract processes only costs
    # additional computing time (measured about a third of the Python computing time, same result)
    cv2.setNumThreads(threads)
    # Memory: only as many pages are in memory at the same time (rendered or in progress) as fit into half of the free
    # memory, according to their actual raster size, calculated *before* rendering. So with large formats and scans
    # of high resolution, fewer pages run in parallel instead of lowering the resolution. A page that alone needs more
    # runs alone (with a note in the log); if the memory then really is not enough, it is repeated with half the resolution
    # (_ocr_page_low_memory).
    # Accuracy "Best": the PaddleOCR service takes (from its first page on) a fixed block, measured including the start of the models
    # and the largest page image; it is subtracted in advance, and the images for PaddleOCR count per page.
    # (If the services have been running since an earlier file of the run, their memory only counts via service.max_memory() as with
    # new services; otherwise both values would subtract it)
    avail = _available_memory() + (service.used_memory() if service is not None else 0)
    budget = 0.5 * avail if service is None else max(0.5 * avail - service.max_memory(), 0.25 * avail)
    rotations = [0] * n
    for i, page in readers.good_pages(doc):
        rotations[i] = page.rotation
    # The reader services load their models while the orientation is checked and the first pages are read
    inventory = readers.ImageInventory(doc) if service is not None else None   # images including the logo of the template
    image_pages = sum(inventory.own_image_content(p) for _, p in readers.good_pages(doc)) if service is not None else 0
    if service is not None:
        service.pages = image_pages
    vl_on = _vl_on(service, vl)
    script_on = _script_on(service, script)
    with_gpu = vl_on and readers.vl_available()       # otherwise only the handwriting is read by a model, on the processor
    if image_pages:
        if with_gpu and LINES_GPU:
            service.lines_on_gpu()
        if formulas and (with_gpu and FORMULAS_GPU or service.glm_formulas):
            service.formulas_on_gpu()
        if vl_on or service.with_handwriting:
            service.vl_start_ahead()             # (the model almost always reads along on pages with images of their own)
    read_rotation = _reading_rotation(doc, rotations, threads, log)
    state = PageProgress()
    same = SamePages()

    def run_page(i, parts, func, *args):
        state.begin(i, parts)
        return func(*args, report=state.for_page(i))
    font_xref = add_text_font(copy)
    total_words, written, failed = 0, set(), {}          # failed: page -> its error

    def reason(e):
        """The error in one line, with its place if nobody expected it"""
        where = [] if isinstance(e, OcrError) else traceback.extract_tb(e.__traceback__)[-1:]
        return (str(e) or type(e).__name__) + "".join(f", {Path(f.filename).name}:{f.lineno}" for f in where)

    def give_up(i, e):
        """Page i keeps its content and gets no text layer."""
        if STRICT:
            raise e
        failed[i] = e
        log("  " + T("WARNING: Page {page} could not be read ({error}) and has no text layer.", page=i + 1, error=reason(e)) + "\n")
        for x in (e, e.__cause__, e.__context__):          # (keeps the traceback, but not the page images in its frames)
            if x is not None:
                traceback.clear_frames(x.__traceback__)

    def write_page(i, words, template=()):
        """Write the text layer of page i and set its rotation. template: text of the slide
        template as a block of its own after it (own lines, after the content of the slide when copying)."""
        nonlocal total_words
        t_write = time.perf_counter()
        try:
            for block in (words, template):                # (the page in doc has rotation 0, like the coordinates of the words)
                if block and insert_words(doc[i], block, font_xref, copy, first=i not in written):
                    written.add(i)
        except Exception as e:                             # noqa: BLE001
            give_up(i, e)
            return
        TIMES.since("write", t_write)
        if auto_rotate:
            rot = dominant_rotation(list(words) + list(template))
            if rot is not None and rot != rotations[i]:
                copy.xref_set_key(copy.page_xref(i), "Rotate", str(rot))
        total_words += len(words) + len(template)
    # Pages that only wait for the reader services any more (light) do not keep the next ones from being read
    at_once = page_workers if service is None else WAITING_PAGES * page_workers
    with ThreadPoolExecutor(cpu) as tess_pool, ThreadPoolExecutor(at_once) as page_pool:
        pending = []                  # (page, job, memory needed)
        # page -> memory it still uses after its main reading (page images) while it waits for the reader services
        # (PageImage.light). Otherwise the peak of the main reading counted until the end of the page: with large pages (photos,
        # notebooks) only one page ran at a time, and processor and graphics card took turns waiting for each other
        # (15 notebook pages: 639 s, one page after the other).
        light = {}
        planned = {}                  # page -> (raster resolution, memory needed), calculated once
        next_page = 0
        render_waits = False          # rendering failed for lack of memory: only again after the next finished page
        # Slide template (logo, footer as an image): on slides (landscape display) the recognition reads its text anew on every slide; it is
        # unified across all slides (readers.TemplateText), so such slides are only written at the end. With accuracy "Best" the
        # template is also cropped away for PaddleOCR.
        landscape = [False] * n
        for k, p in readers.good_pages(doc):
            landscape[k] = (p.cropbox.width > p.cropbox.height) != (read_rotation[k] % 180 == 90)
        templates = readers.slide_templates(doc) if service is not None or any(landscape) else readers.NO_TEMPLATE
        template_text = (readers.TemplateText(templates.text, exact=lambda w: w.var != PADDLE_VAR)
                           if templates.text is not None and any(landscape)
                           and (templates.text < readers.FRAME_WHITE).any() else None)

        def submit_more():
            nonlocal next_page, render_waits
            while (next_page < n and len(pending) <= at_once and sum(i not in light for i, _, _ in pending) < page_workers + (service is None)
                   and not render_waits):
                try:
                    page = doc[next_page]
                    page.set_rotation(0)
                    if next_page not in planned and nothing_to_read(page):
                        TIMES.pages_text_only += 1
                        fut = Future()
                        fut.set_result(([], {}))
                        pending.append((next_page, fut, 0))
                        next_page += 1
                        continue
                    dpi = _render_dpi(page)
                except Exception as e:                             # noqa: BLE001 – the page object itself is damaged
                    give_up(next_page, e)
                    next_page += 1
                    continue
                if next_page not in planned:
                    need = _page_memory(page.rect.width, page.rect.height, dpi)
                    # Accuracy "Best": PaddleOCR only on pages with images of their own (not on slides with just text whose only image is the
                    # logo of the template); its 200 dpi image is skipped there too
                    paddle = service is not None and inventory.own_image_content(page)
                    # formulas: also on pages whose handwriting is a vector drawing (note apps) next to real text
                    only_formulas = FORMULAS_ON_DRAWINGS and formulas and service is not None and not paddle and \
                        readers.much_drawing(page)
                    if paddle or only_formulas:
                        need += readers.image_memory(page.rect.width, page.rect.height)
                    planned[next_page] = dpi, need, paddle or only_formulas, only_formulas
                dpi, need, paddle, only_formulas = planned[next_page]
                if pending and sum(min(light.get(i, m), PAGE_USUAL * m) for i, _, m in pending) + need > budget:
                    return                    # only render when a running page is finished (or light)
                if need > budget:
                    log("  " + T("Note: Page {page} needs about {gb} GB of memory (free: {free} GB) and is processed on its own.", page=next_page + 1,
                                 gb=decimal(need / 2 ** 30), free=decimal(_available_memory() / 2 ** 30)) + "\n")
                try:
                    t_render = time.perf_counter()
                    pimg = render_page(page, dpi)  # only in the main thread (PyMuPDF is not thread-safe)
                    TIMES.since("render", t_render)
                except Exception as e:                             # noqa: BLE001
                    if not _out_of_memory(e):
                        give_up(next_page, e)                      # damaged page, for example
                        next_page += 1
                        continue
                    _release(e)
                    if pending:
                        render_waits = True       # try again as soon as a running page is finished
                        return
                    # nothing else in progress: read it right here alone with half the resolution
                    fut = Future()
                    fut.set_result((_ocr_page_low_memory(page, read_rotation[next_page], tess_pool, threads, fast,
                                                         log, next_page, fraktur), {}))
                    pending.append((next_page, fut, need))
                    next_page += 1
                    continue
                pimg.rotation = read_rotation[next_page]
                pimg.fraktur_mode = fraktur
                pimg.formulas, pimg.only_formulas = formulas and service is not None, only_formulas
                pimg.vl, pimg.script = vl_on, script_on
                pimg.same_pages = same
                if service is None:
                    job = page_pool.submit(run_page, next_page, ("s1", "s2"), ocr_page, pimg, tess_pool, threads,
                                           fast)
                else:                         # separate image for PaddleOCR (200 dpi; also in the main thread)
                    small = None
                    if not paddle:
                        TIMES.pages_without_paddle += 1
                    else:
                        try:
                            t_render = time.perf_counter()
                            small = render_page(page, readers.paddle_dpi(page.rect.width, page.rect.height))
                            small.template = templates.frame
                            TIMES.since("render", t_render)
                        except Exception as e:                     # noqa: BLE001
                            if STRICT and not _out_of_memory(e):
                                raise
                            _release(e)               # page without PaddleOCR then
                    # The reader services count from the beginning, in their order in ocr_page_paddle (PaddleOCR, formulas,
                    # handwriting); otherwise the page would already look finished after the second reading. If one is dropped
                    # (no ink; for portrait pages PaddleOCR is often not worthwhile), the page jumps ahead.
                    landscape = (page.rect.width > page.rect.height) != (read_rotation[next_page] % 180 == 90)
                    parts = ("s1", "s2")
                    if small is not None:
                        parts += (("p",) if not only_formulas else ()) + (("f",) if pimg.formulas else ()) \
                            + (("v",) if (pimg.vl or pimg.script) and not only_formulas else ())
                    # slides (landscape display) are always read by PaddleOCR too
                    if landscape and small is not None:
                        service.start_ahead(image_pages)     # load the models while this page is being read
                        pimg.short = not fast and service.can_read()   # (if PaddleOCR has failed, the full reading right away)
                    rest = pimg.rgb.nbytes + (small.rgb.nbytes * 2 if small is not None else 0) + 2 ** 26
                    pimg.light = lambda i=next_page, rest=rest: light.__setitem__(i, rest)
                    job = page_pool.submit(run_page, next_page, parts, ocr_page_paddle, pimg, tess_pool, threads,
                                           fast, service, small)
                    del small
                pending.append((next_page, job, need))
                del job
                del pimg
                next_page += 1

        submit_more()
        script_pages = set()          # read by Kurrent Transcriber
        done_pages = 0                # without the pages given up
        read_twice = set()            # pages whose reading with the modules failed
        last = (None, None)           # last reported progress and activities
        while pending:
            if cancel and cancel():
                # Discard waiting jobs, end running Tesseract calls and PaddleOCR immediately: when leaving the with blocks, the
                # running pages are still waited for, and they should not only return after a
                # timeout
                page_pool.shutdown(wait=False, cancel_futures=True)
                tess_pool.shutdown(wait=False, cancel_futures=True)
                kill_running()                # first: then pages without an answer from PaddleOCR do not make up for anything
                if service is not None:
                    service.cancel()
                if activity:
                    activity([])
                raise OcrError(T("Canceled"))
            # Take over finished pages immediately (even out of order): a slow page does not hold up the others,
            # and the next page can already be rendered
            finished = wait([f for _, f, _ in pending], timeout=0.25, return_when=FIRST_COMPLETED).done
            TIMES.free = min(TIMES.free, _available_memory())
            done = [p for p in pending if p[1] in finished]
            del finished
            while done:
                i, fut, _ = item = done.pop(0)
                pending.remove(item)
                del item
                low_memory = False
                try:
                    words, _ = fut.result()
                    fix_ai(words)
                    if any(w.var == VL_VAR and w.line[1] >= SCRIPT_LINE for w in words):
                        script_pages.add(i + 1)
                except OcrTimeout as e:                            # all main variants hang
                    log("  " + T("WARNING: Page {page} could not be read ({error}) and has no text layer.", page=i + 1, error=e) + "\n")
                    words = []
                except Exception as e:                             # noqa: BLE001
                    if not _out_of_memory(e):
                        if STRICT or _aborted.is_set():
                            raise
                        if service is None or i in read_twice:
                            give_up(i, e)
                        else:                                      # an error in what the modules returned must not cost the page
                            read_twice.add(i)
                            log("  " + T("Note: Page {page} is read again without the modules ({error}).", page=i + 1, error=reason(e)) + "\n")
                            _release(e)
                            try:
                                pimg = render_page(doc[i], planned[i][0])
                                pimg.rotation, pimg.fraktur_mode = read_rotation[i], fraktur
                                pending.append((i, page_pool.submit(run_page, i, ("s1", "s2"), ocr_page, pimg, tess_pool, threads, fast), planned[i][1]))
                                del pimg
                                continue
                            except Exception as e2:                # noqa: BLE001
                                give_up(i, e2)
                        state.end(i)
                        continue
                    _release(e)                                    # free the image of the failed reading
                    low_memory = True
                if low_memory:
                    del fut                                        # (holds on to the exception of the page)
                    wait([f for _, f, _ in pending])               # first let all other pages finish
                    for _, other, _ in pending:                    # pages that also failed for lack of memory:
                        e = other.exception()                      # free their images too (they are
                        if e is not None and _out_of_memory(e):    # repeated in the same way afterwards)
                            _release(e)
                        del e
                    gc.collect()
                    try:
                        words = _ocr_page_low_memory(doc[i], read_rotation[i], tess_pool, threads, fast, log, i, fraktur)
                    except OcrTimeout as e:
                        log("  " + T("WARNING: Page {page} could not be read ({error}) and has no text layer.", page=i + 1, error=e) + "\n")
                        words = []
                    except Exception as e:                         # noqa: BLE001
                        if _aborted.is_set():
                            raise
                        give_up(i, e)
                        state.end(i)
                        continue
                render_waits = False                               # memory has become free
                later = False
                if landscape[i] and template_text is not None:
                    t_template = time.perf_counter()
                    later = template_text.take(i, words, doc[i])   # write it at the end, with the unified text of the template
                    TIMES.since("template", t_template)
                if not later:
                    write_page(i, words)
                done_pages += 1
                info = state.end(i)
                if info:
                    how = ([f"{info[0]:.0f} s"] + ([T("with PaddleOCR")] if info[1] else [])
                           + (["Fraktur"] if any(w.var == FRAKTUR_VAR for w in words) else [])
                           + ([T("image rectified")] if any(w.var == UNWARPED_VAR for w in words) else []))
                    log("  " + Tn(len(words), "Page {page}: {n} word ({how})", "Page {page}: {n} words ({how})", page=i + 1, how=", ".join(how)) + "\n")
            submit_more()
            if len(failed) == n or len(failed) >= GIVE_UP_AFTER and not done_pages:
                raise next(iter(failed.values()))
            part, active_pages = state.state()
            part += len(failed)
            if progress and done_pages + part != last[0]:
                progress(done_pages + part, n)
            if activity and active_pages != last[1]:
                activity(active_pages)
            last = done_pages + part, active_pages
    if len(failed) == n:
        raise next(iter(failed.values()))
    if activity:
        activity([])
    TIMES.pages_same = same.hits
    if template_text is not None and template_text.pages:
        t_template = time.perf_counter()
        try:
            finish = template_text.words()
        except Exception:                                  # noqa: BLE001 – then every slide with its own readings
            finish = {i: (s[1], s[0]) for i, s in sorted(template_text.pages.items())}
            template_text.spots = 0
        TIMES.since("template", t_template)
        for i, (ws, vw) in finish.items():
            write_page(i, ws, vw)
        if template_text.spots:
            log("  " + T("Recurring text (logos etc.): {n} places read the same way on all pages", n=template_text.spots) + "\n")
    if script_pages:
        log("  " + Tn(len(script_pages), "Read with {model}: page {pages}", "Read with {model}: pages {pages}", model="Kurrent Transcriber",
                      pages=", ".join(map(str, sorted(script_pages)))) + "\n")
    return n, total_words, written


class ReadingSession:
    """The reader services (PaddleOCR, formula recognition, handwriting) for all files of a run: they load their models once instead of
    for every file (PaddleOCR-VL takes about a minute) and end with the session. Reading works as with new services for each file
    (readers.Readers.new_file). Without a session (test tools) every file starts with new services.

    with ReadingSession() as session:
    for … : process_pdf(…, session=session)"""

    def __init__(self):
        self.service = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def carry_on(self):
        """The services of the previous file that are still running, or None (none, or ended after cancelling)."""
        if self.service is not None and self.service.ended:
            self.close()
        return self.service

    def close(self):
        d, self.service = self.service, None
        if d is not None:
            d.close()


def process_pdf(src, dst, log=print, progress=None, cancel=None, auto_rotate=True, fast=False, paddle=False,
                activity=None, fraktur="auto", formulas=False, vl=None, session=None, script=None):
    """OCR for a PDF file. progress(done, pages) continuously reports the progress in pages (with fractions of the pages in
    progress, see PageProgress), activity([Activity, …]) what is being worked on;
    cancel() -> True cancels. paddle: accuracy "Best" (also reads with PaddleOCR, see readers.py). fraktur: "auto" (the script
    detection recognizes Fraktur pages), "always" (every page also with the Fraktur model, the better reading counts), "off".
    formulas: with accuracy "Best" also recognize formulas (PP-FormulaNet; readable text instead of the broken-up reading). vl:
    with accuracy "Best" also read handwriting with a model of its own, if installed; None: environment variable PDF_OCR_VL. script: likewise for old
    German handwriting (Kurrent, Sütterlin); None: environment variable PDF_OCR_KURRENT. session:
    ReadingSession of a run over several files (the services keep running afterwards). Returns (pages, words)."""
    if fraktur not in ("auto", "always", "off"):
        raise ValueError(f"fraktur: auto, always or off, not {fraktur!r}")
    if not TESSERACT.exists():
        raise OcrError(T("Tesseract not found: {path}", path=TESSERACT))
    for lang in (LANG,):
        if not (TESSDATA / f"{lang}.traineddata").exists():
            raise OcrError(T("Language file missing: {path}", path=TESSDATA / (lang + ".traineddata")))
    if not GLYPHLESS_TTF.is_file():
        raise OcrError(T("File missing: {path}", path=GLYPHLESS_TTF))
    if not lexicon.main_list().is_file():
        raise OcrError(T("Word list missing: {path}", path=lexicon.main_list()))

    TIMES.reset()
    with tempfile.TemporaryDirectory() as tmp:
        # Two documents from the same file: pages are loaded and drawn in doc, and copy gets the text layers. When MuPDF loads and draws a page, it adds
        # objects of its own to the document (the appearance of annotations that have none, form fields); written into the same document, their numbers
        # collided with those of the text layer, and a yellow highlight disappeared
        doc, copy = _open_pdf(src), None
        try:
            if doc.needs_pass:
                raise OcrError(T("The PDF is password-protected."))
            if has_invisible_text(doc):
                log("  " + T("The existing OCR text layer is replaced.") + "\n")
                stripped = Path(tmp) / "stripped.pdf"
                if strip_old_ocr(src, stripped, log):
                    doc.close()
                    src, doc = stripped, _open_pdf(stripped)
            copy = _open_pdf(src)
            _load_everything(copy)
            if fraktur == "always" and FRAKTUR_LANG:
                log("  " + T("Blackletter: every page is also read with the blackletter model.") + "\n")
            elif fraktur != "off" and not FRAKTUR_LANG:
                log("  " + T("Note: No blackletter model in tessdata, blackletter is only read normally.") + "\n")
            if doc.get_sigflags() > 0:
                log("  " + T("Note: The PDF is digitally signed. The signature is valid for the original only, not for the copy.") + "\n")
            service = None
            if paddle:
                ok, why = readers.available()
                old = session.carry_on() if session is not None else None
                # free as without running services: what the services of the session use, they would free now without a session
                total, free, promised = _memory()
                in_use = old.used_memory() if old is not None else 0
                free, promised = free + in_use, promised + in_use
                lacking = _memory_lacking(readers.PADDLE_RESERVE, total, free, promised) if ok else None
                if lacking:
                    # PaddleOCR needs up to PADDLE_RESERVE for a page; below that it would push out the program
                    # itself or page heavily, so do not even start it
                    if old is not None:
                        session.close()
                    log("  " + T("Note: Not enough free memory for PaddleOCR (free: {free} GB, needed: about {gb} GB). Reading without PaddleOCR; "
                                 "closing other programs helps.", free=decimal(lacking[0] / 2 ** 30), gb=decimal(lacking[1] / 2 ** 30)) + "\n")
                elif ok:
                    if old is not None:
                        service = old
                        service.new_file(log, free)
                    else:
                        service = readers.Readers(log, free)
                        if session is not None:
                            session.service = service
                    service.with_formulas = formulas
                    service.lacking = _script_memory
                    alone = readers.glm_available()               # GLM-OCR also reads the handwriting; next to Qwen only the formulas
                    service.with_handwriting = alone and (formulas or _vl_on(service, vl))
                    service.glm_formulas = not alone and formulas and readers.hw_folder() is not None
                    lacking = ((service.with_handwriting or service.glm_formulas)
                               and _memory_lacking(readers.PADDLE_RESERVE + readers.HW_RESERVE, total, free, promised))
                    if lacking:
                        service.with_handwriting = service.glm_formulas = False
                        vl = False if alone else vl
                        log("  " + T("Note: Not enough free memory for GLM-OCR (free: {free} GB, needed: about {gb} GB). Reading without it; "
                                     "closing other programs helps.", free=decimal(lacking[0] / 2 ** 30), gb=decimal(lacking[1] / 2 ** 30)) + "\n")
                else:
                    log("  " + T("Note: {reason} Reading without PaddleOCR.", reason=why) + "\n")
            cv_threads = cv2.getNumThreads()
            try:
                n, total_words, written = _process_doc(doc, copy, progress, cancel, auto_rotate, fast, log, service, activity,
                                                       fraktur, formulas and service is not None, vl, script)
            finally:
                cv2.setNumThreads(cv_threads)              # (_process_doc sets them according to the number of pages)
                if service is not None and session is None:
                    service.close()
            t_save = time.perf_counter()
            _save(copy, dst)
            if lost := _lost_pages(dst, written):
                raise OcrError(T("The text layer of page {page} could not be saved.", page=lost[0] + 1))
            TIMES.since("save", t_save)
            log("  " + T("Computing time by stage (parallel pages added up): {times}", times=TIMES.text()) + "\n")
            if TIMES.free < MEMORY_FULL:
                log("  " + T("Note: The memory was almost full at times ({free} GB free), which slows the computer down; closing other programs helps.",
                             free=decimal(TIMES.free / 2 ** 30)) + "\n")
            if TIMES.pages_same:
                log("  " + T("{k} of {n} pages have the same images as an earlier one and were not read again", k=TIMES.pages_same, n=n) + "\n")
            if TIMES.pages_text_only:
                log("  " + T("{k} of {n} pages show only real text, there is nothing to recognize", k=TIMES.pages_text_only, n=n) + "\n")
            if service is not None and TIMES.pages_without_paddle:
                log("  " + T("PaddleOCR not needed on {k} of {n} pages (no image with content of its own)", k=TIMES.pages_without_paddle, n=n) + "\n")
        finally:            # otherwise the temporary file stays locked (Windows)
            doc.close()
            if copy is not None:
                copy.close()
    return n, total_words
