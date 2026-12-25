"""OCR-Engine: legt eine unsichtbare Textebene über jedes erkannte Wort einer PDF.

Ablauf je Seite
  1. Echter (sichtbarer) Text wird im Seitenbild abgedeckt – er bleibt unverändert und wird nicht
     noch einmal erkannt. Eine alte, unsichtbare OCR-Ebene wird vorher entfernt.
  2. Stufe 1: drei Tesseract-Varianten (400 dpi, 300 dpi, Sauvola-Binarisierung) – pro Wort wird
     abgestimmt (Übereinstimmung, Konfidenz, Wörterbuch).
     Liegt die Seite quer/kopfüber (verdächtiges Ergebnis + Tesseract-OSD), wird Stufe 1 gedreht wiederholt.
  3. Stufe 2: was noch nicht sicher erkannt ist, wird in weiteren Varianten gelesen (Hintergrund-
     normalisiert, verkleinert, senkrechte Schrift gedreht, dunkle Flächen invertiert, übersehene Text-
     blöcke einzeln – Ausschnitte gebündelt in wenigen Tesseract-Aufrufen) und gemeinsam mit Stufe 1
     erneut abgestimmt. Gesprenkelte Schwarzweiß-Seiten (Fax) werden vorher von Störpunkten befreit.
  4. Wörterbuch-Korrektur (Umlaute/ß, typische Verwechslungen, getrennte Wörter), dann Einfügen als
     unsichtbarer Text (GlyphLessFont wie Tesseract/OCRmyPDF) mit exakter Position und Leserichtung.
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

import folienmodus
import lexicon
from sprache import T, Tn, komma

# Programmordner: neben der .exe (portable Version) bzw. neben diesem Skript
HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
_BUNDLED = HERE / "tesseract" / "tesseract.exe"       # mitgelieferte Kopie (portable Version)
TESSERACT = _BUNDLED if _BUNDLED.exists() else Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
# Sprachdaten: mitgelieferte (tessdata_best) neben dem Programm, sonst die der Tesseract-Installation
_TESSDATA_CANDIDATES = [HERE / "tessdata", TESSERACT.parent / "tessdata"]
TESSDATA = next((d for d in _TESSDATA_CANDIDATES if (d / "deu.traineddata").is_file()), _TESSDATA_CANDIDATES[0])
LANG = "deu"                  # deu allein ist im Test genauer als deu+eng (Umlaute!) und erkennt Englisch trotzdem
# Schnell-Modus: dasselbe Modell mit ganzzahligen Gewichten (combine_tessdata -c), falls vorhanden
FAST_LANG = "deu_int" if (TESSDATA / "deu_int.traineddata").exists() else LANG
MAIN_DPI, ALT_DPI = 400, 300
# Fraktur (gebrochene Schrift alter Drucke): eigenes Sprachmodell, genommen wird das erste vorhandene (die Modelle
# der UB Mannheim lesen Drucke des 18./19. Jahrhunderts deutlich besser als deu_latf aus tessdata_best).
# PDF_OCR_FRAKTUR=Modellname wählt eines aus, PDF_OCR_FRAKTUR=aus schaltet die Fraktur-Erkennung ab (Vergleiche).
FRAKTUR_MODELLE = ("frak2021", "german_print", "deu_latf")
_FRAKTUR_WAHL = os.environ.get("PDF_OCR_FRAKTUR", "")
FRAKTUR_LANG = (None if _FRAKTUR_WAHL == "aus" else _FRAKTUR_WAHL or
                next((m for m in FRAKTUR_MODELLE if (TESSDATA / f"{m}.traineddata").is_file()), None))
MAX_MPIXELS = 80              # Obergrenze je Variante (sehr große Seiten werden etwas kleiner gelesen)
RENDER_MPIXELS = 120          # Obergrenze beim Rastern der Seite (A0-Pläne würden sonst mehrere GB belegen)
CONFIDENT = 80                # ab dieser Konfidenz gilt ein Wort aus Stufe 1 als sicher (wird für Stufe 2 abgedeckt)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class OcrError(Exception):
    pass


class OcrTimeout(OcrError):
    """Tesseract hat das Zeitlimit eines verzichtbaren Zusatzlaufs überschritten."""


class OcrOutOfMemory(OcrError):
    """Tesseract ist aus Speichermangel abgebrochen (siehe _tesseract_error)."""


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
    rot: int = 0              # Leserichtung als PyMuPDF-Drehwinkel (0, 90 = von unten nach oben, 180, 270)
    var: int = 0              # Variante
    line: tuple = ()          # (Variante, Zeilen-ID)
    lbox: tuple = None        # Box der ganzen Textzeile (Seitenkoordinaten) -> gemeinsame Grundlinie/Größe
    order: tuple = field(default=(0, 0))
    support: int = 1          # wie viele Varianten diese Lesart geliefert haben


_TOKEN = re.compile(r"<span class='(ocr_line|ocr_header|ocr_caption|ocr_textfloat|ocrx_word)' "
                    r"id='[^']*' title=[\"']([^\"']*)[\"'][^>]*>([^<]*)")


def _props(title):
    out = {}
    for part in title.split(";"):
        k, _, v = part.strip().partition(" ")
        out[k] = v
    return out


def parse_hocr(text):
    """-> Liste von Zeilen: (zeilen_props, [(wort, conf, x0, y0, x1, y1), ...])"""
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


# Tesseract findet seine Sprachdaten nicht, wenn im Pfad Zeichen stehen, die nicht zur Sprache von Windows gehören (C:\Users\Uğur\…): dann ab diesem Ordner
_TESS_CWD = None if str(TESSDATA).isascii() else str(TESSDATA.parent)
_running = set()
_running_lock = threading.Lock()
_aborted = threading.Event()        # gesetzt von kill_running(): danach startet kein Tesseract mehr


def _run(cmd, data, threads, timeout=None):
    """Startet Tesseract; laufende Prozesse werden gemerkt, damit ein Abbruch sie beenden kann.
    timeout (s): danach wird der Prozess beendet (nur für zusätzliche, verzichtbare Lesungen)."""
    if _aborted.is_set():
        raise OcrError(T("Abgebrochen"))
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=tess_env(threads), cwd=_TESS_CWD, creationflags=NO_WINDOW)
    with _running_lock:
        _running.add(p)
    if _aborted.is_set():           # Abbruch kam zwischen Start und Eintragen
        p.kill()
    try:
        try:
            out, err = p.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise OcrTimeout(T("Zeitlimit von {n} s überschritten", n=round(timeout)))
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
        raise OcrError(T("Das Seitenbild konnte nicht kodiert werden."))
    return png.tobytes()


def _bmp(img):
    ok, bmp = cv2.imencode(".bmp", img)
    if not ok:
        raise OcrError(T("Das Seitenbild konnte nicht kodiert werden."))
    return bmp


def _ascii_tempdir():
    """Ordner für Zwischendateien an Tesseract – Tesseract öffnet unter Windows nur ASCII-Pfade sicher. Liegt der
    Temp-Ordner unter einem Benutzernamen mit Umlauten, hilft meist sein kurzer 8.3-Name. None: kein solcher Ordner
    (dann gehen Bilder einzeln über stdin)."""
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
# kurzlebige Zwischendatei: Windows schreibt sie möglichst gar nicht erst auf die Platte (O_SHORT_LIVED)
_TMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_SHORT_LIVED", 0)


@contextlib.contextmanager
def _image_source(img):
    """Bild für einen Tesseract-Aufruf -> (Eingabe auf der Befehlszeile, Daten für stdin). Übergeben wird eine
    unkomprimierte Zwischendatei (BMP): Tesseract liest stdin unter Windows sehr langsam, und PNG zu kodieren und zu
    dekodieren kostet mehr als das Schreiben der Datei – gemessen je ganzer Seite 6–19 % weniger Zeit, das Ergebnis
    ist byte-gleich. Ohne ASCII-Zwischenordner wie früher als PNG über stdin."""
    if _TMP is None:
        yield "stdin", _png(img)
        return
    data = _bmp(img)
    with tempfile.TemporaryDirectory(prefix="pdf-ocr-", dir=_TMP, ignore_cleanup_errors=True) as tmp:
        name = os.path.join(tmp, "seite.bmp")
        with os.fdopen(os.open(name, _TMP_FLAGS, 0o600), "wb") as fh:
            fh.write(data)
        del data
        yield name, None


# Speichermangel in Tesseract/Leptonica: C++ "std::bad_alloc" (MinGW-Build: "terminate called after throwing
# an instance of 'std::bad_alloc'"), Leptonica "pixdata_malloc fail", allgemeine Meldungen; Windows beendet den
# Prozess bei Speichermangel mit STATUS_NO_MEMORY (0xC0000017)
_OOM_TEXT = re.compile(r"bad_alloc|malloc.{0,40}fail|alloc(ation)? fail|out of memory|not enough memory|"
                       r"insufficient memory|cannot allocate", re.I)
_OOM_CODES = {0xC0000017, 0xC0000017 - 2 ** 32}


def _tesseract_error(code, err):
    """Fehler eines Tesseract-Aufrufs als Ausnahme – Speichermangel als OcrOutOfMemory, damit die Seite mit
    geringerer Auflösung wiederholt werden kann (statt die ganze Datei abzubrechen)."""
    msg = err.decode("utf-8", "replace").strip()[-500:] or f"Tesseract: {code}"
    if code in _OOM_CODES or _OOM_TEXT.search(msg):
        return OcrOutOfMemory(T("Tesseract: zu wenig Arbeitsspeicher ({fehler})", fehler=msg))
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
    """Mehrere Bilder in *einem* Tesseract-Aufruf (Bildliste): Programmstart und Laden des Sprachmodells
    fallen nur einmal an – bei vielen kleinen Ausschnitten spart das gut die Hälfte der Zeit.
    Das Ergebnis ist dasselbe wie bei Einzelaufrufen. -> Liste (je Bild) wie run_tesseract."""
    if len(imgs) < 2 or _TMP is None:                 # Bildliste nur mit ASCII-Pfaden (Tesseract/Windows)
        return [run_tesseract(img, dpi, psm, config, threads, lang, timeout) for img in imgs]
    with tempfile.TemporaryDirectory(prefix="pdf-ocr-", dir=_TMP, ignore_cleanup_errors=True) as tmp:
        names = []
        for k, img in enumerate(imgs):
            name = os.path.join(tmp, f"{k}.bmp")
            with os.fdopen(os.open(name, _TMP_FLAGS, 0o600), "wb") as fh:
                fh.write(_bmp(img))
            names.append(name)
        listing = os.path.join(tmp, "liste.txt")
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
    """Leserichtung der Zeile im Bild (PyMuPDF-Konvention, Grad gegen den Uhrzeigersinn)."""
    angle = props.get("textangle")
    if angle:
        return int(angle) % 360
    x0, y0, x1, y1 = (int(v) for v in props["bbox"].split())
    # Hohe, schmale Zeile = senkrechte Schrift – aber nicht bei einzelnen schmalen Zeichen ("1", "l", "I")
    if (y1 - y0) > 1.5 * (x1 - x0) and sum(len(w[0]) for w in words) >= 3:
        if len(words) > 1:
            return 270 if words[1][3] > words[0][3] else 90
        return 270
    return 0


def _to_page(pts, img_rot, w_img, h_img):
    """Bildpunkte eines (um img_rot gegen Uhrzeigersinn gedrehten) Bildes -> Punkte im Originalbild."""
    if img_rot == 90:
        return [(h_img - v, u) for u, v in pts]
    if img_rot == 270:
        return [(v, w_img - u) for u, v in pts]
    if img_rot == 180:
        return [(w_img - u, h_img - v) for u, v in pts]
    return pts


_PARA_LIKE = re.compile(r"[(\[]?[8&]{1,2}[.,;:)\]]?")


def _fix_paragraph_sign(t, props, x0, y0, x1, y1):
    """Tesseract liest "§" oft als "8" oder "&". Ein "§" reicht aber deutlich unter die Grundlinie
    (gemessen ~20 % der Wortgröße), eine "8" oder ein "&" nicht (< 4 %)."""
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
    """ocr_words mit Zeitlimit limit (s, None: keins), das außerdem spätestens zum Zeitpunkt deadline endet – die
    Restzeit wird erst beim Start gemessen, Wartezeit in der Warteschlange zählt also mit."""
    if deadline is not None:
        left = deadline - time.monotonic()
        if left < 1:
            raise OcrTimeout(T("Frist abgelaufen"))
        limit = left if limit is None else min(limit, left)
    return ocr_words(*args, timeout=limit)


def ocr_words_until(deadline, img, scale, img_rot, var, psm=3, config=(), threads=1, offset=(0, 0)):
    """ocr_words als Zusatzlesung: Zeitlimit STAGE2_TIMEOUT, aber höchstens bis zur Frist der Seite."""
    left = min(STAGE2_TIMEOUT, deadline - time.monotonic())
    if left < 1:
        return []
    return ocr_words(img, scale, img_rot, var, psm, config, threads, offset, LANG, left)


def ocr_words(img, scale, img_rot, var, psm=3, config=(), threads=1, offset=(0, 0), lang=LANG, timeout=None):
    """Tesseract auf img; liefert Wörter in Seitenkoordinaten (pt).
    scale = Pixel pro pt des *ungedrehten* Bildes, offset = Lage eines Ausschnitts (Pixel)."""
    return _page_words(run_tesseract(img, 72 * scale, psm, config, threads, lang, timeout), img.shape, scale,
                       img_rot, var, offset)


def read_batch(imgs, dpi, psm=6, threads=1, timeout=None, deadline=None):
    """Sammelaufruf (run_tesseract_batch) mit Rückfall: Überschreitet er das Zeitlimit, wird er in Gruppen zu
    CROP_SPREAD Bildern parallel neu gelesen, eine Gruppe halbiert und neu gelesen – so geht nur der eine
    schwierige Ausschnitt verloren, nicht alle. Damit die Teilaufrufe zusammen nicht beliebig lange dauern, gilt
    für den ganzen Vorgang eine Frist (STAGE2_DEADLINE ab dem ersten Aufruf, höchstens bis zur übergebenen Frist
    der Seite); was bis dahin nicht gelesen ist, bleibt ungelesen.
    -> je Bild die Zeilen wie run_tesseract, oder None, wenn das Bild nicht gelesen werden konnte."""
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
            # Gruppen parallel: verloren geht wie bei einem Aufruf je Gruppe höchstens die Gruppe mit dem
            # schwierigen Ausschnitt, nicht der halbe Sammelaufruf
            parts = [imgs[k:k + CROP_SPREAD] for k in range(0, len(imgs), CROP_SPREAD)]
            with ThreadPoolExecutor(min(len(parts), 4)) as ex:
                done = list(ex.map(lambda part: read_batch(part, dpi, psm, threads, timeout, deadline), parts))
            return [lines for part in done for lines in part]
        half = len(imgs) // 2
        return (read_batch(imgs[:half], dpi, psm, threads, timeout, deadline)
                + read_batch(imgs[half:], dpi, psm, threads, timeout, deadline))


CROP_BORDER = 20              # Pixel weißer Rand um Ausschnitte: knapp beschnittene Zeichen liest Tesseract
                              # unsicher (eine einzelne "2": Sicherheit 44 statt 71)


def ocr_words_batch(items, scale, psm=6, threads=1, timeout=None, deadline=None):
    """Mehrere Ausschnitte gleicher Auflösung in einem Tesseract-Aufruf.
    items: [(Bild, Drehung, Variante, Versatz)] -> Wörter in Seitenkoordinaten."""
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
# Bildvorbereitung
# --------------------------------------------------------------------------------------------

def resize_to(img, factor):
    if abs(factor - 1) < 1e-3:
        return img
    interp = cv2.INTER_CUBIC if factor > 1 else cv2.INTER_AREA
    return cv2.resize(img, None, fx=factor, fy=factor, interpolation=interp)


def normalize_background(gray):
    """Teilt durch den geschätzten Hintergrund -> farbige Flächen werden weiß, schwacher Kontrast wird verstärkt.
    Der (glatte) Hintergrund wird auf einem verkleinerten Bild geschätzt – gleiches Ergebnis, viel schneller."""
    k = max(15, (min(gray.shape) // 40) | 1)
    f = min(1.0, 8 / k)                                # Strukturelement im kleinen Bild ~8 Pixel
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
    """Findet dunkle Flächen (z.B. Kästen mit heller Schrift). -> Liste (x0, y0, x1, y1) in Pixeln."""
    f = min(1.0, 25 / scale)                     # ca. 25 Pixel pro pt -> ~1/4 der Auflösung
    small = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    k = max(5, int(3 * scale * f) | 1)           # ~3 pt Fenster: Schrift wird "verschmiert", Fläche bleibt
    blur = cv2.blur(small, (k, k))
    dark = (blur < 110).astype(np.uint8)
    dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((k, k), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(dark)
    out = []
    for x, y, w, h, area in stats[1:]:
        if w < 4 * k or h < 2 * k:               # zu klein für Text
            continue
        pad = k
        out.append((max(0, int((x - pad) / f)), max(0, int((y - pad) / f)),
                    min(gray.shape[1], int((x + w + pad) / f)), min(gray.shape[0], int((y + h + pad) / f))))
    return out


def merge_boxes(boxes, gx, gy):
    """Vereinigt Rechtecke (x0, y0, x1, y1), die mit Abstand gx/gy aneinanderstoßen."""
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
    """Tinte in Arbeitsauflösung (~3 Pixel pro pt, ~216 dpi): >= 40 Graustufen dunkler als der Hintergrund.
    -> (Maske 0/1, Verkleinerung)"""
    f = min(1.0, 3 / scale)
    small = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    small = cv2.medianBlur(small, 3)
    return (normalize_background(small) < 215).astype(np.uint8), f


def ink_regions(gray, scale, max_regions=150, karte=None):
    """Bereiche mit noch nicht erkannter "Tinte" (Textzeilen/-blöcke), in Pixeln.
    Tesseracts Seitenanalyse übersieht manchmal ganze Blöcke (z.B. blasse Kleinschrift) –
    einzeln gelesen werden sie meist einwandfrei erkannt. karte: ink_map(gray, scale), falls schon berechnet."""
    raw, f = karte or ink_map(gray, scale)
    px = scale * f                                # Pixel pro pt in der Karte
    ink = cv2.dilate(raw, cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, int(1.5 * px)), max(1, int(0.8 * px)))))
    n, _, stats, _ = cv2.connectedComponentsWithStats(ink)
    boxes, dashes = [], []
    for x, y, w, h, area in stats[1:]:
        if h < 3 * px and 2 * px <= w <= 16 * px and w >= 2 * h:   # (Minus großer Schrift: über 10 pt breit)
            dashes.append((x, y, x + w, y + h))    # flach: Minus-/Bindestrich (kein eigener Block)
            continue
        if h < 3 * px or w < 2 * px or h > 300 * px:   # Rauschen bzw. riesige Fläche
            continue
        if area < 0.15 * w * h:                    # nur dünne Linien/Rahmen
            continue
        boxes.append((x, y, x + w, y + h))
    boxes = merge_boxes(boxes, 3 * px, 2.5 * px)   # Wörter -> Zeilen -> Absätze
    boxes = [b for b in boxes if (b[3] - b[1]) >= 4 * px and (b[2] - b[0]) >= 2 * px]   # auch einzelne "1"
    # Ein Minuszeichen direkt links vor einem Block gehört dazu ("-2" in einer Matrix) – sonst schneidet der
    # Ausschnitt das Vorzeichen ab
    for dx0, dy0, dx1, dy1 in dashes:
        cy = (dy0 + dy1) / 2
        for k, (x0, y0, x1, y1) in enumerate(boxes):
            if -2 * px <= x0 - dx1 <= 2 * px and dx0 < x0 and y0 < cy < y1:    # (darf etwas überlappen)
                boxes[k] = (min(x0, dx0), y0, x1, y1)
                break
    # Fotos und gefüllte Flächen (über die Hälfte "Tinte") sind keine Textblöcke – sonst verdrängen große
    # Bilder auf Folien die kleinen Tabellen und Beschriftungen aus der Auswahl
    boxes = [b for b in boxes if raw[b[1]:b[3], b[0]:b[2]].mean() <= 0.5]
    boxes.sort(key=lambda b: -(b[2] - b[0]) * (b[3] - b[1]))
    pad = 2 * px
    return [(max(0, int((x0 - pad) / f)), max(0, int((y0 - pad) / f)),
             min(gray.shape[1], int((x1 + pad) / f)), min(gray.shape[0], int((y1 + pad) / f)))
            for x0, y0, x1, y1 in boxes[:max_regions]]


def vertical_regions(gray, scale, max_regions=30, karte=None):
    """Mögliche senkrechte Schrift (Achsenbeschriftungen, Randtexte), in Pixeln: Buchstaben, die
    übereinander statt nebeneinander stehen, ergeben hohe, schmale Blöcke. Nur diese Ausschnitte
    werden gedreht gelesen – statt der ganzen Seite in zwei Drehrichtungen. karte: wie ink_regions."""
    ink, f = karte or ink_map(gray, scale)
    px = scale * f
    # Buchstaben und Wörter einer senkrechten Zeile verbinden (Lücken entlang der Zeile bis ~4 pt,
    # auch über Punkt/Komma in Zahlen), Nachbarspalten kaum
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
    """Pixel von Rahmen/Kästchen: Formen, deren Pixel fast nur auf dem Umriss liegen und die mindestens
    drei gerade Seiten haben (große Winkel ab 15 pt: zwei). Zurückgegeben wird nur der Umriss –
    Schrift, die einen Rahmen innen berührt, bleibt erhalten."""
    n, lab, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    min_side, big_side = min_side_pt * scale, big_side_pt * scale
    band = max(2, int(0.8 * scale))
    out = np.zeros_like(ink)
    for i in np.nonzero((stats[1:, 2] >= min_side) & (stats[1:, 3] >= min_side))[0] + 1:
        x, y, w, h, area = stats[i]
        sub = lab[y:y + h, x:x + w] == i
        inner = sub[band:-band, band:-band].sum() if w > 2 * band and h > 2 * band else 0
        if inner > 0.15 * area:
            continue                                   # zu viel "Inhalt" -> eher Zeichen oder Grafik
        sides = [sub[:band].any(0).mean(), sub[-band:].any(0).mean(),
                 sub[:, :band].any(1).mean(), sub[:, -band:].any(1).mean()]
        n_sides = sum(c >= 0.7 for c in sides)
        if n_sides >= 3 or (n_sides == 2 and w >= big_side and h >= big_side):
            edge = np.zeros_like(sub)
            edge[:band], edge[-band:], edge[:, :band], edge[:, -band:] = True, True, True, True
            out[y:y + h, x:x + w] |= (sub & edge).astype(np.uint8)
    return out


def remove_lines(gray, scale):
    """Entfernt Tabellen-/Formularlinien, Rahmen und Kästchen (z.B. Checkboxen) aus dem Bild.
    Tesseract liest Linien sonst als "I", "|" usw. und überspringt Text zwischen Kästchen.
      1. Rahmen und Kästchen (nur ihr Umriss)
      2. lange Linien (>= 30 pt) per morphologischem Öffnen – so lang ist kein Buchstabenstrich
      3. übrig gebliebene dünne Striche (>= 10 pt lang, <= 1,5 pt dick), z.B. Kastenseiten"""
    norm = normalize_background(gray)
    light = (norm < 230).astype(np.uint8)              # auch hellgraue Kästchen (nur für Rahmen)
    ink = (norm < 180).astype(np.uint8)                # deutliche Linien (bei unscharfen Scans sonst
    if not light.any():                                # verschmelzen Buchstabenränder zu "Linien")
        return gray
    remove = _frame_pixels(light, scale)
    L = max(15, int(30 * scale))
    T = max(3, int(2.5 * scale))
    opened = None

    def outside_filled(mask):
        """Gefüllte Flächen (dicker als 2,5 pt, z.B. dunkle Kästen mit heller Schrift) samt Umgebung bleiben
        unangetastet – sonst würden Lücken zwischen hellen Buchstaben als Linien gelten. Gerechnet wird nur um das, was
        entfernt werden soll: Das Dehnen mit dem großen Kreis ist der teuerste Schritt, Textseiten brauchen es nicht."""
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
    # Ein senkrechter Strich mit Buchstaben dicht daneben ist ein "l", "I" oder "1" größerer Schrift
    # (ab ~14 pt so lang wie ein Kastenrand) – kein Linienrest. Kastenränder haben Abstand zum Inhalt.
    # Ein allein stehender senkrechter Strich ("I", "l", "|" in Formeln, Tabellen, Beschriftungen) bleibt
    # ebenfalls stehen, sofern er nicht an eine bereits entfernte Linie stößt (dann ist er ein Kastenrand)
    # oder mit weiteren Linienstücken in einer Spalte fluchtet (unterbrochene/gestrichelte Achse).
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
    remove |= _frame_pixels(rest, scale)               # Kästen, die erst ohne Linien frei stehen
    remove = outside_filled(remove)
    if not remove.any():
        return gray
    # Wo Buchstaben eine Linie berühren oder kreuzen (z.B. Unterlänge des "g" auf der Tabellenlinie),
    # bleibt die Linie stehen; Pixel, die zu Schrift gehören, werden nie gelöscht.
    text = light & (1 - remove)
    d = max(2, int(0.7 * scale))
    seg = max(3, int(3 * scale))
    vert = cv2.morphologyEx(remove, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, seg)))
    t = max(1, int(0.3 * scale))                                                             # echte Berührung
    near_v = cv2.dilate(text, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 2 * t + 1)))     # Schrift darüber/darunter
    left = cv2.dilate(text, np.ones((1, d + 1), np.uint8), anchor=(d, 0))                   # Schrift links …
    right = cv2.dilate(text, np.ones((1, d + 1), np.uint8), anchor=(0, 0))                  # … und rechts
    crossing = left & right
    # waagerechte Linie: stehen lassen, wo Schrift sie berührt; senkrechte nur, wo Schrift sie kreuzt
    protect = np.where(vert > 0, crossing, near_v).astype(np.uint8)
    remove &= 1 - protect
    remove = cv2.dilate(remove, np.ones((3, 3), np.uint8)) & (1 - text)
    out = gray.copy()
    out[remove > 0] = 255
    return out


def _ellipse(k):
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))


def _open_ellipse(mask, k):
    """Wie cv2.morphologyEx(mask, cv2.MORPH_OPEN, _ellipse(k)) für Masken 0/1, nur meist viel schneller: Ein Kreis
    passt nur dorthin, wo auch das Quadrat in seinem Innern passt, und das prüft ein rechteckiges Erodieren in
    konstanter Zeit je Pixel. Passt es nirgends (dünne Schrift, Linien), ist das Ergebnis leer; sonst wird nur im
    umschließenden Rechteck der gefundenen Stellen (samt Kreisradius) gerechnet."""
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
    centers = np.zeros_like(eroded)                    # nur hier stimmt das Erodieren (ganzer Kreis im Ausschnitt)
    centers[y - y0:y - y0 + h, x - x0:x - x0 + w] = eroded[y - y0:y - y0 + h, x - x0:x - x0 + w]
    out[y0:y1, x0:x1] = cv2.dilate(centers, circle)
    return out


GRUND_LUECKE = 8              # pt: so schmale Lücken farbigen Papiers gehören zum Papier (to_gray)
FARBGRUND_ANTEIL = 0.25       # ab diesem Anteil farbiger Fläche an der Seite: farbiges Papier/farbiger Hintergrund


def to_gray(rgb, scale):
    """Graustufen, bei denen farbige Schrift auf weißem Grund dunkel bleibt (z.B. hellgrünes Logo):
    auf (fast) weißem Hintergrund zählt der dunkelste Farbkanal, sonst die normale Helligkeit –
    so werden farbig hinterlegte Flächen (z.B. Textmarker) nicht dunkel."""
    lum = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    mn = np.minimum(np.minimum(rgb[..., 0], rgb[..., 1]), rgb[..., 2])    # (schneller als rgb.min(axis=2))
    colorful = (cv2.subtract(lum, mn) > 40).astype(np.uint8)
    if not colorful.any():
        return lum                                     # keine kräftigen Farben auf der Seite
    k = max(5, int(6 * scale) | 1)                     # größer als jeder Schriftstrich
    # Heller Hintergrund: nach morphologischem Schließen von mn über 200 – dasselbe wie: nicht in einer dunklen Fläche,
    # in die dieser Kreis ganz hineinpasst
    bright = _open_ellipse((mn <= 200).astype(np.uint8), k) == 0
    # Nur dünne farbige Strukturen (Schrift, Striche bis ~4 pt) werden dunkel; farbig gefüllte Flächen
    # (Kreise, Balken, Legendenfelder) behalten ihre Helligkeit – sonst werden sie zu "Buchstaben".
    d = max(3, int(4 * scale) | 1)
    thick = cv2.dilate(_open_ellipse(colorful, d), np.ones((3, 3), np.uint8))
    if GRUND_LUECKE and np.count_nonzero(thick[::4, ::4]) >= FARBGRUND_ANTEIL * thick[::4, ::4].size:
        # Farbiges Papier (oder Hintergrund): Seine schmalen Lücken zwischen Wörtern und in Buchstaben sind keine
        # farbige Schrift. Dunkel gemacht, liest Tesseract sie als Striche ("let-me-first" auf gelbem Papier).
        D = max(5, int(GRUND_LUECKE * scale) | 1)
        thick = cv2.morphologyEx(thick, cv2.MORPH_CLOSE, np.ones((D, D), np.uint8))
    return np.where(bright & (thick == 0), mn, lum).astype(np.uint8)


def despeckle(gray, scale):
    """Entfernt Störpunkte (Fax, verschmutzte Scans): winzige, einzelne Pünktchen, die Tesseract sonst
    als Punkt, Komma, Anführungszeichen oder Umlaut liest. Greift nur auf deutlich gesprenkelten Seiten;
    i-Punkte, Satzzeichen und Striche sind größer und bleiben erhalten. Nur bei Schwarzweiß-Seiten –
    in Graustufenbildern sind einzelne dunkle Pixel oft Teil feiner Schrift."""
    sample = gray[::3, ::3]
    if np.count_nonzero((sample > 40) & (sample < 215)) > 0.03 * sample.size:
        return gray
    ink = (gray < 128).astype(np.uint8)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    if n < 2:
        return gray
    tiny = np.flatnonzero(stats[1:, 4] <= max(1, round(0.25 * scale * scale))) + 1   # < 0,25 pt²
    if len(tiny) < 300 or len(tiny) < 0.2 * (n - 1):
        return gray
    spots = np.isin(lab, tiny)
    out = gray.copy()
    out[spots] = cv2.medianBlur(gray, 5)[spots]
    return out


def _heller_grund(gray):
    """Trennt die Binarisierung auf dieser Seite Weiß von einer hellen Fläche statt Schrift vom Papier? Auf einer weißen
    Folie mit beigem Scan liegt die Otsu-Schwelle (Tesseract binarisiert so) bei 226 und die "dunkle" Klasse im Mittel
    bei 198 (Schrift: unter 150): Das Bild wird schwarz, Tesseract findet darin kein einziges Wort, und weil alle Lesungen
    sich dann einig sind, kommt auch keine weitere dazu."""
    t, dunkel = cv2.threshold(gray, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    return cv2.countNonZero(dunkel) > 0 and cv2.mean(gray, dunkel)[0] >= HELLER_GRUND


def _nur_rauschen(norm):
    """Besteht das hintergrundbereinigte Bild nur noch aus Bildrauschen? (siehe RAUSCH_SCHWELLE)"""
    schwelle, tinte = cv2.threshold(norm, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    return schwelle >= RAUSCH_SCHWELLE and cv2.countNonZero(tinte) >= RAUSCH_TINTE * tinte.size


def has_ink(gray):
    """Gibt es auf dem (abgedeckten) Bild überhaupt noch etwas zu lesen? Gemessen am Papierton der Seite,
    damit auch sehr blasse Schrift (heller als Grauwert 215) nicht als leere Seite gilt."""
    sample = cv2.medianBlur(gray, 3)[::2, ::2].astype(np.int16)   # einzelne Rauschpixel zählen nicht
    paper = int(np.median(sample))
    # dunkle wie helle Abweichung vom Hintergrund: auch weiße Schrift auf dunkler Folie ist Text
    return np.count_nonzero(np.abs(sample - paper) >= 25) > 0.0001 * sample.size


# --------------------------------------------------------------------------------------------
# Abstimmung
# --------------------------------------------------------------------------------------------

def _same_spot(a, b):
    ox = min(a.x1, b.x1) - max(a.x0, b.x0)
    oy = min(a.y1, b.y1) - max(a.y0, b.y0)
    if ox <= 0 or oy <= 0:
        return False
    if a.rot in (90, 270) or b.rot in (90, 270):   # senkrecht: Rollen von x und y tauschen
        return ox >= 0.5 * min(a.x1 - a.x0, b.x1 - b.x0) and oy >= 0.3 * min(a.y1 - a.y0, b.y1 - b.y0)
    return oy >= 0.5 * min(a.y1 - a.y0, b.y1 - b.y0) and ox >= 0.3 * min(a.x1 - a.x0, b.x1 - b.x0)


def _drop_multiline(words):
    """Verwirft unsichere Lesungen, die über mehrere Textzeilen reichen: Liest eine Variante eine zweizeilige
    Matrix "1 1 1 / 1 1 1" als ein Wort ("ROLLEN", Sicherheit 33), während andere Varianten dort sichere
    einzelne Wörter in zwei verschiedenen Zeilen sehen, ist das kein Wort – es würde sonst als einzige Lesung,
    die die ganze Stelle abdeckt, die richtigen Einzelwörter überstimmen."""
    sure = [w for w in words if w.conf >= 90 and w.rot == 0 and lexicon.is_valid(w.text)]
    if not sure:
        return words
    band = collections.defaultdict(list)
    for s in sure:
        band[int((s.y0 + s.y1) / 2 // 10)].append(s)
    out = []
    for w in words:
        if w.conf < 70 and w.rot == 0:
            # überdeckte sichere Wörter anderer Varianten – nicht dieselbe Lesung (die ist kein zweites Wort)
            covered = []
            for b in range(int(w.y0 // 10), int(w.y1 // 10) + 1):
                for s in band.get(b, ()):
                    cx, cy = (s.x0 + s.x1) / 2, (s.y0 + s.y1) / 2
                    if (s.var != w.var and s.text != w.text
                            and w.x0 <= cx <= w.x1 and w.y0 <= cy <= w.y1):
                        covered.append(s)
            # zwei davon in getrennten Zeilen (übereinander, ohne sich senkrecht zu überlappen)
            if any(a.y1 <= c.y0 for a in covered for c in covered):
                continue
        out.append(w)
    return out


def _clusters(words):
    """Gruppen von Lesungen verschiedener Varianten an derselben Stelle (_same_spot, über Ketten verbunden), in der
    Reihenfolge ihres ersten Worts. Verglichen werden nur Paare, die sich in x und y überdecken (sonst ist es nie
    dieselbe Stelle): je 10-pt-Band nach x sortiert, jedes Paar nur im ersten gemeinsamen Band."""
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
        active = []                                    # frühere Wörter des Bands, die rechts noch weiterreichen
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
    # Silbentrennungs-Reste am Zeilenende ("Umgebungstem-") sind keine ganzen Wörter -> kein Bonus
    return all(lexicon.is_valid(w.text) and not w.text.endswith("-") for w in ws)


def _span(ws):
    """Ausdehnung einer Wortgruppe in Leserichtung (Lesart einer Variante bzw. ganzer Cluster)."""
    horiz = sum(1 for w in ws if w.rot in (0, 180)) >= len(ws) / 2
    if horiz:
        return max(w.x1 for w in ws) - min(w.x0 for w in ws)
    return max(w.y1 for w in ws) - min(w.y0 for w in ws)


def vote(words, weights, valid_bonus=0.6, min_single_conf=40):
    """Wählt je Wortposition die beste Lesart über alle Varianten.
    weights: Gewicht je Variante. Gibt die gewählten Wörter zurück (mit Konfidenz der Gewinner)."""
    out = []
    # Lesungen, die viel zu breit für ihre Zeichenzahl sind (ein "2" über eine halbe Zeile, gelesen aus
    # Störpunkten), sind kein Text – sie dürfen gute Lesungen an derselben Stelle nicht verdrängen.
    words = [w for w in words if _MATH.fullmatch(w.text) or
             _extent(w)[0] / max(len(w.text), 1) <= 2.5 * max(_extent(w)[1], 1e-3)]
    words = _drop_multiline(words)
    for g in _clusters(words):
        by_var = collections.defaultdict(list)
        for w in g:
            by_var[w.var].append(w)
        hyps = {}
        for v, ws in by_var.items():
            # In senkrechten und waagerechten Lesarten nicht mischen: Mehrheitsrichtung der Variante
            ws.sort(key=_reading_key)
            key = " ".join(w.text for w in ws)
            conf = sum(w.conf for w in ws) / len(ws)
            h = hyps.setdefault(key, [0.0, ws, 0, conf, 0.0])
            h[0] += weights.get(v, 1.0) * max(conf, 0) / 100
            h[2] += 1
            h[3] = max(h[3], conf)
            if weights.get(v, 1.0) * conf > h[4]:
                h[1], h[4] = ws, weights.get(v, 1.0) * conf   # Positionen der verlässlichsten Lesung verwenden
        # Abdeckung: eine Lesart, die nur einen kleinen Teil der Stelle erklärt (Punkt, Wortteil),
        # zählt entsprechend weniger als eine, die das ganze Wort abdeckt ("vesto" < "finvesto").
        span = max(_span(g), 1e-3)
        # Haben Hauptvarianten hier waagerechten Text gesehen (breite Box, mehrere Zeichen), sind seitliche
        # Lesungen unwahrscheinlich (eine liegende "2" sieht aus wie ein "N").
        # Ebenso, wenn eine Hauptvariante hier sicher ein gültiges waagerechtes Zeichen gelesen hat
        # (Tabellenspalte "3", die quer gelesen "WW" ergibt).
        horizontal = any(ws[0].var < 10 and all(w.rot == 0 for w in ws)
                         and ((len(key) >= 2 and (max(w.x1 for w in ws) - min(w.x0 for w in ws))
                               >= 1.2 * (max(w.y1 for w in ws) - min(w.y0 for w in ws)))
                              or (cf >= 90 and _all_valid(ws)))
                         for key, (sc, ws, nv, cf, _) in hyps.items())
        # Haben mindestens zwei Varianten hier sicher dasselbe gültige Wort bzw. dieselbe Zahl gelesen, ist
        # eine ungültige Lesung (Matrix-Ziffer "1" neben der Klammer als "N" oder "©") nur halb so viel wert.
        sure_valid = any(nv >= 2 and cf >= 90 and _all_valid(ws) for sc, ws, nv, cf, _ in hyps.values())
        # Eine sichere, gültige aufrechte Lesung (Hauptvariante oder gezielte aufrechte Nachlese) macht kurze
        # quer gelesene Lesungen an derselben Stelle unwahrscheinlich ("0" statt "©").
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
            continue    # nur eine Variante hat hier etwas gesehen, unsicher und kein Wort -> Rauschen
        anchor = min(w.order for w in by_var[0]) if 0 in by_var else None
        for k, w in enumerate(ws):
            order = (anchor[0], anchor[1], k) if anchor else None
            out.append(Word(w.text, conf if n_var > 1 else w.conf, w.x0, w.y0, w.x1, w.y1, w.rot,
                            w.var, w.line, w.lbox, order, n_var))
    return out


def reading_order(words):
    """Sortiert Wörter in Lesereihenfolge. Wörter mit Anker (aus Variante 0) behalten Tesseracts
    Reihenfolge; die übrigen werden neben das nächste verankerte Wort derselben Zeile gestellt."""
    anchored = [w for w in words if w.order is not None]
    # Wörter einer erkannten Formelzeile ohne Anker bleiben beisammen und in Formelreihenfolge: Platz sucht nur das erste,
    # die übrigen folgen ihm (einzeln nach der Lage geordnet, wurde "√(7x + 11) = x - 3" zu "- √(7x + 11) 3 = x")
    formelzeilen = collections.defaultdict(list)
    for w in words:
        if w.order is None and isinstance(w.line, tuple) and len(w.line) == 3 and w.line[0] == "F":
            formelzeilen[w.line].append(w)
    folgende = {id(w) for ws in formelzeilen.values() for w in ws[1:]}
    for w in words:
        if w.order is not None or id(w) in folgende:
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
            score = d if d >= -1 else 1e5 - d          # bevorzugt: Nachbar links davon (in Leserichtung)
            if best_d is None or score < best_d:
                best, best_d = a, score
        if best is None:
            w.order = (10 ** 6, round(w.y0), round(w.x0))
        else:
            after = best_d < 1e5
            w.order = best.order + ((0.5,) if after else (-0.5,))
    for ws in formelzeilen.values():
        kopf = ws[0].order
        for k, w in enumerate(ws):
            w.order = kopf + (k,)
    return sorted(words, key=lambda w: w.order)


def dedupe(words):
    """Entfernt Doppelte innerhalb einer Variante (überlappende Ausschnitte)."""
    out = []
    by_var = collections.defaultdict(list)
    for w in words:
        dup = False
        for o in by_var[w.var]:
            ix = min(o.x1, w.x1) - max(o.x0, w.x0)
            iy = min(o.y1, w.y1) - max(o.y0, w.y0)
            if ix > 0 and iy > 0 and ix * iy > 0.5 * min((o.x1 - o.x0) * (o.y1 - o.y0), (w.x1 - w.x0) * (w.y1 - w.y0)):
                dup = True
                if w.conf > o.conf:   # bessere Lesung behalten
                    o.text, o.conf = w.text, w.conf
                break
        if not dup:
            by_var[w.var].append(w)
            out.append(w)
    return out


_CODE = re.compile(r"[A-ZÄÖÜ][A-Za-z]{0,2}-?\d{1,4}[a-z]?")    # Bezeichner wie P1, F2, A4, B12, KW23


_SHORT_NUMBER = re.compile(r"[-+—–−]?\d{1,3}(?:[.,]\d{1,3})?")


def _number_in_row(w, numbers):
    """Kurze Zahl aus einem Nachlese-Ausschnitt, die in einer Zahlenreihe steht (Matrix, Tabelle): mindestens
    zwei weitere Zahlen gleicher Schriftgröße auf derselben Höhe in der Nähe. Dort genügt eine geringere
    Sicherheit als für einzelne Zeichen sonst – eine einzelne Ziffer liest Tesseract im Ausschnitt meist
    richtig, aber oft mit Sicherheit unter 85."""
    if w.rot != 0 or w.var not in (21, 22) or w.conf < 60 or not _SHORT_NUMBER.fullmatch(w.text):
        return False
    h, cy = w.y1 - w.y0, (w.y0 + w.y1) / 2
    n = 0
    for o in numbers:
        oh = o.y1 - o.y0
        if (o is w or not 0.6 * h <= oh <= 1.6 * h or abs((o.y0 + o.y1) / 2 - cy) > 0.35 * h
                or (o.x1 > w.x0 and o.x0 < w.x1)                    # dieselbe Stelle (andere Lesung)
                or min(abs(o.x0 - w.x1), abs(w.x0 - o.x1)) > 8 * h):
            continue
        n += 1
        if n >= 2:
            return True
    return False


def good_extra_word(w):
    """Strenger Filter für Wörter aus Stufe 2 (gedrehte/invertierte Varianten liefern eher Rauschen)."""
    core = lexicon.core_of(w.text)
    if not core or sum(c.isalnum() for c in core) / len(core) < 0.75:
        return False
    if w.rot in (90, 270) and len(core) <= 2 and (w.y1 - w.y0) <= (w.x1 - w.x0):
        return False                   # "senkrechtes" Kurzwort in einer breiten Box = waagerechter Text seitlich gelesen
    code = bool(_CODE.fullmatch(core))
    if code and w.rot == 0:
        return w.conf >= 60            # Beschriftungen in Grafiken (P1, F2 …) sind oft fett/klein gesetzt
    valid = lexicon.is_valid(w.text) or code
    if len(core) <= 2:                 # einzelner Buchstabe (Achsen-/Bildbeschriftung "H", "N") nur sehr sicher
        return (valid and w.conf >= 85) or (len(core) == 1 and core.isalpha() and w.conf >= 90)
    if any(c.isalpha() for c in core) and any(c.isdigit() for c in core) and len(core) < 5 and not valid:
        return False
    return w.conf >= (60 if valid else 80)


# --------------------------------------------------------------------------------------------
# Nachbearbeitung
# --------------------------------------------------------------------------------------------

_MATH = re.compile(r"[=+\-−–·×÷→←↔<>≤≥±%°~/≈≠]{1,3}")
_BOX_LETTERS = re.compile(r"[ILlUuHNEJT|\[\]()1!]+")   # so "liest" Tesseract Linien und Kästchen
_ROMAN = re.compile(r"(?=[MDCLXVI])M{0,3}(C[MD]|D?C{0,3})(X[CL]|L?X{0,3})(I[XV]|V?I{0,3})")


def _extent(w):
    """(Ausdehnung in Leserichtung, quer dazu)"""
    return (w.x1 - w.x0, w.y1 - w.y0) if w.rot in (0, 180) else (w.y1 - w.y0, w.x1 - w.x0)


def _solid(gray, scale, w, ref):
    """Besteht die "Schrift" in der Box überwiegend aus gefüllten Symbolen (▲, ●, ■) – oder gar nicht aus Strichen?
    Solche Formen sind konvex und lückenlos (Füllgrad gegenüber ihrer konvexen Hülle > 90 %) und etwa
    so breit wie hoch. Buchstaben haben Löcher oder Einbuchtungen (P, 2, m), gerade Striche (I, l, 1)
    sind viel schmaler als hoch. Kleine Zeichen ("=", Punkte) werden nicht geprüft."""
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
        return True                                  # praktisch keine Schrift in der Box (z.B. graues Feld)
    k = max(3, int(0.25 * ref * scale) | 1)          # dünne Linien (z.B. an ein Dreieck anschließend) ablösen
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
    """Besteht die Lesung nur aus einem schrägen, geraden Strich (Stück einer gestrichelten Linie)?"""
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
        return False                                   # mehrere Teile -> eher Schrift
    pts = cv2.findNonZero((lab == k).astype(np.uint8))
    (cx, cy), (a, b), angle = cv2.minAreaRect(pts)
    long_, short = max(a, b), max(min(a, b), 1.0)
    if long_ < 3 * short:
        return False                                   # nicht strichförmig
    ang = angle % 90
    return 20 <= ang <= 70                             # schräg (senkrecht/waagerecht wären "l", "1", "-")


def _is_dot(gray, scale, w):
    """Ist die Lesung ein gefüllter runder Punkt (Aufzählungszeichen •)?"""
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
    if stats[1:, 4].sum() - area > 0.15 * area:        # mehr als nur Störpünktchen daneben
        return False
    if not 0.7 <= cw / max(ch, 1) <= 1.4:
        return False
    contours, _ = cv2.findContours((lab == k).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    hull = cv2.contourArea(cv2.convexHull(max(contours, key=cv2.contourArea)))
    return hull > 0 and area / hull > 0.85 and area > 0.6 * cw * ch


def _mask_size(mask_rects):
    """Typische Höhe des echten Texts der Seite (Bezugsgröße für plausible, wenn sie selbst zu wenig Sicheres liest)."""
    sizes = sorted(r[3] - r[1] for r in mask_rects) or [10.0]
    return sizes[len(sizes) // 2]


ABDECKUNG_ANTEIL = 0.6        # so viel eines abgedeckten echten Zeichens muss in einer Wortbox liegen (s. _abdeckungsrest)


def _abdeckungsrest(x0, y0, x1, y1, m):
    """Liegt ein abgedecktes echtes Zeichen (m: Zeichenboxen in pt als Feld n×4) überwiegend in der Box (x0, y0, x1, y1)?
    Dann hat die Erkennung dort keinen neuen Text gelesen, sondern einen Rest des Abdeckens: den Kreis um eine abgedeckte
    Ziffer (Nummernkreise einer Schrittfolge: "©", "QQ00QÖ0Q&2000"), den Balken um abgedeckte helle Schrift (dunkle
    Tabellenköpfe: "=", "MM", "___5_._N___") – oder den echten Text noch einmal. Auf einer Vorlesung mit echtem Text
    waren alle 31 erkannten "Wörter" solche Reste, 29 davon fängt diese Prüfung."""
    if m is None or not len(m):
        return False
    bx = np.clip(np.minimum(m[:, 2], x1) - np.maximum(m[:, 0], x0), 0, None)
    by = np.clip(np.minimum(m[:, 3], y1) - np.maximum(m[:, 1], y0), 0, None)
    return bool((bx * by >= ABDECKUNG_ANTEIL * (m[:, 2] - m[:, 0]) * (m[:, 3] - m[:, 1])).any())


def plausible(words, page_w, page_h, mask_rects, gray=None, scale=1.0):
    """Verwirft Lesungen, die geometrisch oder inhaltlich nicht zu Text passen (typisch für Linien,
    Kästchen und Grafiken): unmögliche Zeichenbreiten, riesige "Wörter", Kästchen-Buchstaben,
    als Buchstaben gelesene Symbole (gefüllte Dreiecke, Kreise)."""
    sizes = sorted(_extent(w)[1] for w in words
                   if w.conf >= 80 and len(lexicon.core_of(w.text)) >= 3 and lexicon.is_valid(w.text))
    ref = sizes[len(sizes) // 2] if len(sizes) >= 5 else _mask_size(mask_rects)
    page = pymupdf.Rect(0, 0, page_w, page_h)
    echt = np.asarray(mask_rects, float).reshape(-1, 4) if mask_rects else None
    out = []
    for w in words:
        r = pymupdf.Rect(w.x0, w.y0, w.x1, w.y1)
        inside = r & page
        if r.is_empty or inside.get_area() < 0.5 * r.get_area():
            continue                                   # (überwiegend) außerhalb der Seite
        w.x0, w.y0, w.x1, w.y1 = inside.x0, inside.y0, inside.x1, inside.y1
        if _abdeckungsrest(w.x0, w.y0, w.x1, w.y1, echt):
            continue                                   # Rest des Abdeckens echten Texts (Kreis, Balken) oder Doppelung
        core = lexicon.core_of(w.text) or w.text
        along, across = _extent(w)
        if ((w.text in _BULLET_LIKE or (w.text == "." and across >= 0.3 * ref))   # "." nur, wenn größer als ein Punkt
                and across <= 0.9 * ref and _is_dot(gray, scale, w)):
            w.text = "•"                               # Aufzählungspunkt (Tesseract liest "+", "*", "e" …)
            out.append(w)
            continue
        ratio = along / max(len(w.text), 1) / max(across, 1e-3)
        math = _MATH.fullmatch(w.text) and w.support >= 2 and w.conf >= 80   # "=", "–" sind flach und breit
        if not math and (ratio > 1.6 or (len(w.text) >= 2 and ratio < 0.12)):
            continue                                   # Zeichen viel zu breit/schmal für die Höhe
        if across > 4 * ref and len(core) <= 3 and not (w.conf >= 90 and lexicon.is_german(core)):
            continue                                   # riesiges Kurz-"Wort" (z.B. aus einem Rahmen)
        if across > 5 * ref and not (w.conf >= 90 and lexicon.is_german(core)):
            continue                                   # viel größer als jede Schrift der Seite (Grafik)
        if sum(c in "OoQ°" for c in core) >= 0.6 * len(core) and not (len(core) >= 3 and lexicon.is_german(core)):
            continue                                   # Kreise als "O", "Q" gelesen
        if len(core) <= 3 and core not in ("/", "\\") and _diagonal_stroke(gray, scale, w):
            continue                                   # Strich einer schrägen (gestrichelten) Linie als "x", "7"
        if len(core) <= 3 and not core.isdigit() and not math and _solid(gray, scale, w, ref):
            continue                                   # gefülltes Symbol (▲, ●) als Buchstabe gelesen
        if across < 0.35 * ref and not math:
            continue                                   # viel kleiner als jede Schrift (Punkte, Krümel) – außer "=", "+" …
        if (len(core) >= 2 and _BOX_LETTERS.fullmatch(core) and not core.isdigit()
                and not (len(core) >= 3 and lexicon.is_german(core) and w.conf >= 60) and not _ROMAN.fullmatch(core)):
            continue                                   # "IL", "HN", "LuLu" … aus Kästchen/Linien
        if len(core) == 1 and w.support < 2 and w.conf < (40 if core in "§%&€$#" else 60):
            continue                                   # einzelnes unsicheres Zeichen, nur von einer Variante
        if len(core) <= 3 and w.support < 2 and w.conf < 50 and not core.isdigit():
            continue                                   # kurzes, sehr unsicheres Wort aus nur einer Variante
                                                       # ("ba", "bl" auf gestrichelten Linien)
        out.append(w)
    # Unsichere Lesungen in Fotos (Luftbilder, Platinen …): Tesseract findet in Textur oft "Buchstaben"
    # (N, A, 4, DEN …). Fotos erkennt man an ihren vielen Grautönen – Grafiken, Tabellen, Logos, Formeln
    # und Scans bestehen dagegen aus wenigen Tönen (Hintergrund, Flächenfarben, Schrift).
    keep = []
    for w in out:
        core = lexicon.core_of(w.text) or w.text
        strong = len(core) >= 5 and w.conf >= 85 and lexicon.is_valid(w.text)
        weak = w.var >= 10 or (w.support == 1 and len(core) <= 3)     # nur Nachlese bzw. Einzellesung
        if weak and not strong and _tone_concentration(gray, scale, w) < 0.4:
            continue
        keep.append(w)
    return keep


def _tone_concentration(gray, scale, w):
    """Anteil der Umgebung (3 Zeichenhöhen Rand), der auf die drei häufigsten Grautonstufen entfällt."""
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
_NEG_NUMBER = re.compile(r"[-—–‒−]{1,2}(\d[\d.,]*)")    # Minus als Gedankenstrich gelesen: "—1", "-—2"


def postprocess(words):
    """Umlaut-/ß-Korrektur und Zusammenführen getrennter Wörter ('C elsius' -> 'Celsius')."""
    # Überwiegend englische Seite? Dann keine Eindeutschung ("fur" -> "für", "Uber" -> "Über") und das englische I
    # ("|" -> "I" nach Lage wurde am Prüfsatz 2026-12-03 widerlegt: Tabellenlinien wurden zu "I")
    english_page = lexicon.englische_seite(w.text for w in words)
    for w in words:
        w.text = _SYMBOLS.get(w.text, w.text)  # typische Lesungen von Pfeilen
        m = _NUM_WITH_BAR.match(w.text)       # "1.234,56|" -> "1.234,56" (Rest einer Tabellenlinie)
        if m:
            w.text = m.group(1) or m.group(2)
        m = _NEG_NUMBER.fullmatch(w.text)     # einheitlich "-1" (so findet die Suche negative Zahlen)
        if m:
            w.text = "-" + m.group(1)
        w.text = lexicon.correct(w.text, w.conf, english=english_page)
        if _CODE_LIKE.search(w.text) and ("”" in w.text or "“" in w.text) and "„" not in w.text:
            w.text = w.text.replace("”", '"').replace("“", '"')   # Programmcode: gerade Anführungszeichen
    # Die Nachbearbeitung nach Lage (Zusammenfügen, Trennen, Entzerren) rechnet in Leserichtung: Wörter
    # gedrehter Zeilen (quer oder kopfstehend gescannt) werden dafür vorübergehend aufgerichtet.
    out = []
    for rot in sorted({w.rot for w in words}):
        group = [w for w in words if w.rot == rot]
        if rot not in (0, 90, 180, 270):
            out.extend(group)
            continue
        _reorient(group, rot, upright=True)
        group = _postprocess_upright(group)
        _reorient(group, rot, upright=False)
        out.extend(group)
    _fix_decimal_points(out)
    return out


def _turn_box(b, rot, upright):
    """Rechteck in ein Koordinatensystem mit waagerechter Leserichtung (upright) und zurück.
    Leserichtung je Drehung wie _DIR: 90 = von unten nach oben, 180 = kopfüber, 270 = von oben nach unten."""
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


def _postprocess_upright(words):
    """Zusammenführen getrennter Wörter, Zahlen, Trennen zusammengeklebter Wörter – für Wörter mit
    waagerechter Leserichtung (rot 0)."""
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
                    # Stütze wie Konfidenz: so sicher wie der schwächere Teil (folienmodus.lohnt zählt sie)
                    merged[-1] = Word(joined, min(p.conf, w.conf), p.x0, min(p.y0, w.y0), w.x1, max(p.y1, w.y1),
                                      0, p.var, p.line, p.lbox, p.order if p.order is not None else w.order,
                                      min(p.support, w.support))
                    continue
            merged.append(w)
        out.extend(merged)
    out = _join_numbers(out)
    out = [part for w in out for part in _split_glued(w)]
    _fix_page_ref(out)
    _fix_paragraph_refs(out)
    _fix_micro(out)
    _untangle(out)
    return out


_PARA_ALONE = re.compile(r"([(\[]?)(8|88|\$|\$\$|&)")
_PARA_TARGET = re.compile(r"\d{1,4}[a-z]?[.,;:)]*")


def _fix_paragraph_refs(words):
    """Verweise "(8 145", "88 145 ff.": Das "§" las Tesseract als "8", und die Prüfung seiner Unterlänge (_fix_paragraph_sign)
    griff nicht. Vor einer Zahl ist es ein Paragraph, wenn die Seite auch sicher gelesene "§" enthält."""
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
    """"µ" lesen beide Engines als "u" oder "p": Stehen auf einer Seite mindestens zwei "<Zahl> um" (Wellenlängen in
    Diagrammen), sind es Mikrometer – ein einzelnes kann deutsche Prosa sein ("von 10 um 5 erhöht")."""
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
    """Quellenangaben "…(2015), S. 94": Tesseract liest das "S." vor einer Seitenzahl oft als "5."."""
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


_NUM_HEAD = re.compile(r"^[+-]?\d[\d.,]*[.,:;]$")        # "16." "52.319," "07.12." ("22.05:" = verlesener Punkt)
_NUM_TAIL = re.compile(r"^\d[\d.,]*[.,;:]?$")
_NUM_WHOLE = re.compile(r"^[+-]?(\d{1,3}(\.\d{3})+(,\d+)?|\d+,\d+|\d{1,2}\.\d{1,2}\.(\d{2}|\d{4}))$")
_NUM_SURE = re.compile(r"^[+-]?(\d{1,3}(\.\d{3})+,\d{2}|\d{1,2}\.\d{1,2}\.\d{4})$")   # Betrag, Datum


def _num_head_fix(t):
    """Verlesenes Trennzeichen am Ende eines Zahlteils: ":" -> ".", ";" -> ","."""
    return t[:-1] + {":": ".", ";": ","}.get(t[-1], t[-1])


def _join_numbers(words):
    """Fügt Zahlen zusammen, die Tesseract nach Punkt oder Komma getrennt hat ("07.12." + "2022",
    "52.319," + "04") – bei kleiner Lücke (kein Leerzeichen) und wenn eine gültige Zahl entsteht;
    ergibt sich ein vollständiger Betrag oder ein Datum, darf die Lücke etwas größer sein (Faxe, Scans)."""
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
                break                                    # fertig, sonst nächstes Stück anhängen ("21." "02." "2026")
    return [w for w in words if id(w) not in drop]


def _untangle(words):
    """Überlappende Wörter derselben Zeile (aus verschiedenen Varianten, z.B. "für" + "quality." mit zu
    breiter Box) werden auseinandergerückt – sonst verschmelzen sie im PDF zu "fürquality."."""
    hor = sorted((w for w in words if w.rot == 0), key=lambda w: w.x0)
    for i, a in enumerate(hor):
        for b in hor[i + 1:]:
            if b.x0 >= a.x1:
                break
            ha, hb = a.y1 - a.y0, b.y1 - b.y0
            if min(a.y1, b.y1) - max(a.y0, b.y0) < 0.5 * min(ha, hb):
                continue                                    # andere Zeile
            gap = 0.15 * min(ha, hb)
            wa, wb = a.x1 - a.x0, b.x1 - b.x0
            if b.x1 <= a.x1:                                # b liegt in a: nur am Rand auflösen
                if b.x0 - a.x0 < 0.25 * wa and a.x1 - b.x1 > 0.4 * wa:
                    a.x0 = b.x1 + gap                       # b am linken Rand von a
                elif a.x1 - b.x1 < 0.25 * wa and b.x0 - a.x0 > 0.4 * wa:
                    a.x1 = b.x0 - gap                       # b am rechten Rand von a
            elif a.x1 - b.x0 < 0.6 * min(wa, wb):           # teilweise Überlappung: in der Mitte teilen
                m = (a.x1 + b.x0) / 2
                a.x1, b.x0 = m - gap / 2, m + gap / 2


_LETTERS = "A-Za-zÄÖÜäöüß"
_GLUE_WORD_NUM = re.compile(rf"^([{_LETTERS}][{_LETTERS}-]{{3,}}[.,;:]?)([+-]?\d{{1,3}}(?:\.\d{{3}})*,\d+|\d{{3,}})$")
_GLUE_NUM_WORD = re.compile(rf"^([+-]?\d{{1,3}}(?:\.\d{{3}})*,\d+|\d{{3,}})([{_LETTERS}][{_LETTERS}-]{{3,}}[.,;:]?)$")


def _split_glued(w):
    """Trennt Wörter, bei denen Tesseract das Leerzeichen übersehen hat:
    "Auflösung29.152,61", "3139Baustelle" (Wort + Zahl) und "GebäudeGutschrift" (zwei deutsche Wörter)."""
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
                if lexicon.is_german(a) and lexicon.is_german(b) and len(lexicon.core_of(b)) >= 4:
                    parts = [a, b]
                break
    if not parts:
        return [w]
    width = w.x1 - w.x0
    x = w.x0
    out = []
    for k, p in enumerate(parts):          # Breite anteilig nach Zeichenzahl (Lücke für das Leerzeichen)
        pw = width * len(p) / (len(t) + 0.5)
        x0 = x if k == 0 else w.x1 - pw
        out.append(Word(p, w.conf, x0, w.y0, x0 + pw, w.y1, w.rot, w.var, w.line, w.lbox, w.order, w.support))
        x = x0 + pw
    return out


_DE_AMOUNT = re.compile(r"^[+-]?\d{1,3}(\.\d{3})*,\d{2}$")
_EN_AMOUNT = re.compile(r"^[+-]?\d{1,3}(,\d{3})*\.\d{2}$")
_BAD_AMOUNT = re.compile(r"^([+-]?\d{1,3}(?:\.\d{3})+)\.(\d{2})$")


def _fix_decimal_points(words):
    """"22.984.13" ist in keinem Zahlenformat gültig. Schreibt die Seite sonst deutsche Beträge
    ("1.234,56"), war das letzte Trennzeichen ein als Punkt gelesenes Komma."""
    cores = [lexicon.core_of(w.text) for w in words]
    de = sum(1 for c in cores if _DE_AMOUNT.match(c))
    en = sum(1 for c in cores if _EN_AMOUNT.match(c) and "," in c)
    if de < 2 or de <= 2 * en:
        return
    for w, c in zip(words, cores):
        m = _BAD_AMOUNT.match(c)
        if m:
            w.text = w.text.replace(c, f"{m.group(1)},{m.group(2)}")


# --------------------------------------------------------------------------------------------
# Seite
# --------------------------------------------------------------------------------------------

@dataclass
class PageImage:
    rgb: np.ndarray        # Farbbild der Seite (ungedreht)
    scale: float           # Pixel pro pt
    mask: list             # Rechtecke (pt) mit echtem Text
    rotation: int = 0      # /Rotate der Seite: gelesen wird in Anzeige-Ausrichtung
    bilder: list = field(default_factory=list)    # große Bilder: (Rechteck in pt, Streckung Bildpunkt-Höhe/-Breite)
    fraktur: list = field(default_factory=list)   # von ocr_page gesetzt: mit dem Fraktur-Modell gelesene Bereiche
    fraktur_modus: str = "auto"   # Fraktur-Nachlese: "auto" (Schrifterkennung), "immer" (jede Seite prüfen), "aus"
    gleiche: object = None        # GleicheSeiten des Dokuments: gleich aussehende Seiten nur einmal lesen
    vorlage: object = None        # Folienmodus: Bild der Folienvorlage für den Zuschnitt (folienmodus.folienvorlagen)
    kurz: bool = False            # Folienmodus: PaddleOCR liest diese Seite mit, siehe verkürzte Lesung bei STAGE1
    formeln: bool = False         # Folienmodus: Formeln erkennen (PP-FormulaNet, Einstellung "Formeln erkennen")
    nur_formeln: bool = False     # ... nur deswegen mit PaddleOCR (Handschrift als Vektorzeichnung neben echtem Text)
    vl: bool = False              # Folienmodus: PaddleOCR-VL liest mit (Grafikkarte; Handschrift, siehe _vl_einsetzen)
    leicht: object = None         # Folienmodus: meldet, dass die Hauptlesung fertig ist (ihr Speicher ist frei)
    einig: tuple = (0, 0, (), ())  # Buchstabenwörter von PaddleOCR auf der Seite, davon von Tesseract genauso gelesen, alle einzeln (_einigkeit)


# Verkürzte Lesung: Querformat-Seiten, die PaddleOCR mitliest, brauchen nur die 400-dpi-Hauptlesung und keine
# Ganzseiten-Nachlese "norm". Bildfolien sind sich fast nie einig (Sauvola lief auf 19 von 19 Folien, 500 dpi auf 15),
# aber diese Lesarten sind es, die PaddleOCR dort ersetzt: 1707 Wörter auf 32 Seiten: 1591 statt 1585 Treffer, 1667 statt
# 1669 gelesen, 154 statt 300 s Tesseract. Liest PaddleOCR die Seite dann doch nicht, holt ocr_page_folie die volle Lesung
# nach. Die Nachlese "small" bleibt: ohne sie gingen weitere 24 Treffer verloren.
STAGE1 = [  # (name, dpi, Tesseract-Konfiguration, Gewicht, Vorverarbeitung)
    ("400", MAIN_DPI, (), 1.2, None),
    ("300", ALT_DPI, (), 1.0, None),
    ("sauvola", MAIN_DPI, ("-c", "thresholding_method=2"), 1.0, None),
]
EXTRA_VARIANT = ("500", 500, (), 1.0, None)   # vierte Lesart nur für schwierige Seiten (Varianten uneinig)
HARD_AGREEMENT = 0.93
DARK_PAGE = 100               # Median-Grauwert, unter dem eine Seite als dunkel gilt (wird umgekehrt)
DESKEW_MIN = 1.0              # ab dieser Schräglage (Grad) wird die Seite vor der Erkennung gerade gedreht
                              # (darunter liest Tesseract selbst gut; Drehen verwischt dann eher)
STAGE2 = {"norm", "vertical", "small", "dark", "ink"}   # Nachlese-Varianten (Stufe 2)
CROP_SPREAD = 5               # Ausschnitte in Stufe 2 reihum auf Gruppen dieser Größe verteilt (groß und klein gemischt)
CROP_BATCH = 20               # Ausschnitte je Tesseract-Aufruf (mehrere Gruppen): Programmstart und Laden des Sprach-
                              # modells (~0,13 s) kosten mehr als das Lesen von fünf Ausschnitten (je ~0,01 s)
# Zeitgrenzen je Seite – Obergrenzen gegen hängende Tesseract-Läufe; normale Seiten brauchen einen Bruchteil:
#   Hauptlesung                                   je Variante STAGE1_CALL_BASE + STAGE1_CALL_PER_MP je Megapixel,
#                                                 alle zusammen STAGE1_DEADLINE: hängt eine Variante, endet sie
#                                                 nach ihrem Limit und die übrigen tragen; hängen alle, bleibt die
#                                                 Seite ohne Text (Warnung im Protokoll)
#   Zusatzlesungen (Ausrichtung, Nachlese,        STAGE2_PAGE_DEADLINE (regulär), dabei je Aufruf
#   Ausschnitte, Zahlen-Nachlese)                 STAGE2_TIMEOUT und je Sammellauf STAGE2_DEADLINE
#   Wiederholung der Hauptlesung, wenn die Seite  verlängerte Frist: doppelte Dauer der ersten Hauptlesung +
#   gedreht erkannt wurde                         ROTATION_RETRY_MIN, mindestens bis zur regulären Frist der
#                                                 Zusatzlesungen, höchstens STAGE1_DEADLINE (große Pläne brauchen
#                                                 für die Wiederholung so lange wie für die erste Lesung)
STAGE1_DEADLINE = 600         # s für die Hauptlesung einer Seite insgesamt
STAGE1_CALL_BASE, STAGE1_CALL_PER_MP = 60, 5   # Zeitlimit je Hauptlesung (eine Variante): 60 s + 5 s je Megapixel –
                              # gemessen höchstens 1 s/MP (A0-Poster voller Text, 80 MP: 75 s; A4 dicht: 5 s), also
                              # über 5-fache Reserve; eine hängende Variante endet so, ohne die anderen aufzuhalten
STAGE2_TIMEOUT = 30           # s je Nachlese-Aufruf: bei Bildrauschen kann psm 11 sonst minutenlang suchen
STAGE2_DEADLINE = 60          # s für einen Sammel-Nachlesevorgang insgesamt (samt geteilter Wiederholungen)
ROTATION_RETRY_MIN = 30       # s, die die Wiederholung auf dem gedrehten Bild mindestens bekommt
STAGE2_PAGE_DEADLINE = 120    # s für alle Zusatzlesungen einer Seite zusammen; was bis dahin nicht gelesen ist,
                              # behält die Hauptlesung
# Ganzseiten-Nachlese (psm 11) entfällt, wenn nach dem Abdecken nur Bildrauschen übrig ist (_nur_rauschen): Otsu-Schwelle
# des hintergrundbereinigten Bilds (so binarisiert auch Tesseract) ab RAUSCH_SCHWELLE und dabei mindestens RAUSCH_TINTE
# der Seite "Tinte". Otsu wählt so eine Schwelle nur, wenn fast nichts wirklich Dunkles mehr da ist (schon 1 % dunkle
# Pixel ziehen sie in die Mitte) – dann gilt fast weißes Rauschen als Schrift, und Tesseract sucht darin in Tausenden
# Flecken nach Wörtern: gemessen 5–50 s je Seite statt unter 1 s, und ob das vor STAGE2_TIMEOUT fertig wurde, hing von
# der Last ab. Auf den betroffenen Seiten der Testkorpora (schief15n, hscan): gleiche Trefferzahl, 5 falsche Wörter weniger.
RAUSCH_SCHWELLE = 245
RAUSCH_TINTE = 0.05
HELLER_GRUND = 185            # so hell (Mittel) ist die dunkle Klasse der Binarisierung, wenn sie keine Schrift ist (_heller_grund)
# Bereiche gezielt neu lesen (_bereiche_nachlesen): Fraktur-Seiten mit dem Fraktur-Modell, gestreckte Bilder entzerrt
FRAKTUR_PRUEF_ANTEIL = 0.7    # Bilder, von deren Text weniger als dieser Anteil sicher und gültig gelesen ist, versucht
FRAKTUR_PRUEF_ZEICHEN = 40    # "auto" auch mit dem Fraktur-Modell, wenn darin mindestens so viele Zeichen gelesen wurden
FRAKTUR_KONFIDENZ = 1.0       # Script-Konfidenz der Tesseract-OSD, ab der eine Seite als Fraktur gilt (gemessen: Fraktur-
                              # Folien 1,5–12,7; keine andere Seite der Testdaten wurde überhaupt als Fraktur gemeldet)
BILD_ANTEIL = 0.03            # Bilder ab diesem Anteil der Seitenfläche sind eigene Bereiche
STRECKUNG = 1.15              # ab diesem Verhältnis von Höhe zu Breite eines Bildpunkts (oder umgekehrt) gilt ein Bild
                              # als gestreckt – etwa ein in eine Folie verzerrt eingefügter Buchscan
FRAKTUR_VAR, ENTZERRT_VAR = 40, 41   # Varianten der so gelesenen Wörter


def _cap(dpi, shape, scale):
    """Begrenzt die Pixelzahl sehr großer Seiten."""
    mp = shape[0] * shape[1] * (dpi / 72 / scale) ** 2 / 1e6
    return dpi * min(1.0, (MAX_MPIXELS / mp) ** 0.5) if mp > 0 else dpi


_ROTATE = {90: cv2.ROTATE_90_COUNTERCLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_CLOCKWISE}


AGREEMENT = 0.97   # stimmen 400- und 300-dpi-Lesung so weit überein, entfällt die Sauvola-Variante


def run_stage1(gray, scale, pool, threads, img_rot, weights, fast=False, deadline=None, report=None, kurz=False):
    """Hauptvarianten mit Abstimmung. Erst 400 + 300 dpi; nur wenn sie sich nicht weitgehend einig
    sind, kommt die Sauvola-Variante dazu (spart auf sauberen Seiten ein Drittel der Rechenzeit).
    deadline: Zeitpunkt, bis zu dem die Varianten fertig sein müssen (danach OcrTimeout für die Variante).
    report: Fortschritt der Seite (Fortschritt.melde), Teil "s1". kurz: nur 400 dpi (verkürzte Lesung, siehe STAGE1).
    -> (alle Rohwörter, abgestimmte Wörter)"""
    # Schnell-Modus: ganzzahliges Sprachmodell (aus demselben Modell erzeugt, ~30 % schneller)
    lang = FAST_LANG if fast else LANG
    try:
        words = _stage1_variants(gray, scale, pool, threads, img_rot, (0,) if kurz else (0, 1), lang, deadline, report,
                                 (0.0, 0.6))
    except OcrOutOfMemory:
        raise
    except OcrError:
        if not kurz:
            raise
        kurz = False                                   # die einzige Lesart ist gescheitert: die nächste trägt
        words = _stage1_variants(gray, scale, pool, threads, img_rot, (1,), lang, deadline, report, (0.0, 0.6))
    voted = vote(words, weights)
    total = sum(len(w.text) for w in voted)
    agreed = sum(len(w.text) for w in voted if w.support >= 2)
    if fast or (total and (kurz or agreed >= AGREEMENT * total)):
        return words, voted
    try:
        words += _stage1_variants(gray, scale, pool, threads, img_rot, (2,), LANG, deadline, report, (0.6, 0.85))
    except OcrError:
        return words, voted                            # Frist abgelaufen oder Absturz: die ersten Varianten tragen
    voted = vote(words, weights)
    if EXTRA_VARIANT is not None:
        total = sum(len(w.text) for w in voted)
        agreed = sum(len(w.text) for w in voted if w.support >= 2)
        if total and agreed < HARD_AGREEMENT * total:       # schwierige Seite: noch eine Lesart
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
        limit = STAGE1_CALL_BASE + STAGE1_CALL_PER_MP * img.size / 1e6   # eigenes Limit je Variante (Größe)
        jobs.append(pool.submit(_ocr_words_by, deadline, limit, img, scale * f, img_rot, v, 3, cfg, threads, (0, 0),
                                lang))
    words, errors = [], []
    for k, j in enumerate(jobs, 1):
        try:
            words.extend(j.result())
        except OcrError as e:          # eine einzelne Variante darf scheitern, die anderen tragen
            errors.append(e)
        if report:
            report("s1", span[0] + (span[1] - span[0]) * k / len(jobs),
                   T("Hauptlesung: {k} von {n} Lesarten fertig", k=k, n=len(jobs)) if span[0] == 0 else T("zusätzliche Lesart"))
    if jobs and len(errors) == len(jobs):
        msg = T("Tesseract ist gescheitert: {fehler}", fehler=errors[0])
        if any(isinstance(e, OcrOutOfMemory) for e in errors):
            raise OcrOutOfMemory(msg)
        raise OcrTimeout(msg) if all(isinstance(e, OcrTimeout) for e in errors) else OcrError(msg)
    return words


def quality(words):
    """Menge sicher erkannten Textes (Zeichen in sicheren, gültigen Wörtern)."""
    return sum(len(w.text) for w in words if w.conf >= CONFIDENT and lexicon.is_valid(w.text))


def suspicious(words):
    """Deutet das Ergebnis auf eine falsch ausgerichtete Seite hin?"""
    total = sum(len(w.text) for w in words)
    if total < 40:
        return total > 0
    vertical = sum(len(w.text) for w in words if w.rot != 0)
    q = quality(words)
    return q < 0.6 * total or (vertical > 0.3 * total and q < 0.9 * total)


LAGE_PROBEN = 3               # Stichproben für die Drehung eines Scans (_lesedrehung)
LAGE_DPI = 300                # (150 dpi reicht für feinen Druck nicht: Die Erkennung bleibt dann unsicher)
LAGE_MAX_PT2 = 2.1e6          # größere Seiten (über A2) werden nicht geprüft: Das Bild wäre zu groß, einzelne fängt _ocr_upright ab
LAGE_LESART = 1               # Leseprobe der Lage (_lage_nach_lesung): eine Lesung je Drehung mit dieser Lesart aus STAGE1
LAGE_VORSPRUNG = 2.0          # die beste Drehung muss so viel mehr sicher erkannten Text liefern wie die zweitbeste
LAGE_MIN_ZEICHEN = 40         # und mindestens so viele Zeichen in sicheren, gültigen Wörtern


def detect_orientation(gray, scale, threads, deadline=None, sicher=False):
    """Tesseract-OSD: um wie viel Grad (gegen den Uhrzeigersinn) muss das Bild gedreht werden, und in welcher
    Schrift ist es gesetzt? -> (Drehung, Schrift, Schrift-Konfidenz). Drehung 0, wenn die Seite richtig liegt oder
    die Erkennung unsicher ist (mit sicher=True dann None: 0 heißt so nur "liegt richtig"); ("", 0) als Schrift, wenn
    OSD keine meldet (oder die Frist der Seite abgelaufen ist)."""
    unklar = None if sicher else 0
    timeout = STAGE2_TIMEOUT if deadline is None else min(STAGE2_TIMEOUT, deadline - time.monotonic())
    if timeout < 1:
        return unklar, "", 0.0
    img = resize_to(gray, 300 / 72 / scale)
    try:
        with _image_source(img) as (src, data):
            code, out, err = _run([str(TESSERACT), src, "stdout", "--psm", "0", "--dpi", "300"], data, threads,
                                  timeout)
    except OcrTimeout:
        return unklar, "", 0.0
    out = out.decode("utf-8", "replace")
    s = re.search(r"Script: (\w+)", out)
    sc = re.search(r"Script confidence: ([\d.]+)", out)
    script = (s.group(1), float(sc.group(1))) if s and sc else ("", 0.0)
    r = re.search(r"Rotate: (\d+)", out)
    c = re.search(r"Orientation confidence: ([\d.]+)", out)
    if not r or not c or float(c.group(1)) < 5:
        return (unklar,) + script
    cw = int(r.group(1)) % 360          # OSD: Drehung im Uhrzeigersinn, die den Text aufrichtet
    return ((360 - cw) % 360,) + script


def _lage_nach_lesung(gray, scale, threads):
    """Lage eines Scans nach Lesbarkeit: je Drehung eine Lesung (Lesart LAGE_LESART); es gilt die Drehung (gegen den
    Uhrzeigersinn, wie detect_orientation) mit klar am meisten sicher erkanntem, gültigem Text, sonst None. Die Lage-
    erkennung (OSD) verwechselt auf Formularen und Tabellen mit wenig Fließtext gern 90° und 270°: Kopfüber gelesener
    Text ergibt dagegen kaum gültige Wörter ("apjundsıseg" statt "Basispunkte"). Es zählen nur Zeilen, die in der
    jeweiligen Lage waagerecht liegen: Seitlich liegende Zeilen erkennt Tesseract selbst als senkrechte Schrift und liest
    sie in einer der beiden Lagen richtig – sonst lägen 180° und 270° gleichauf."""
    _, dpi, cfg, _, pre = STAGE1[LAGE_LESART]
    f = _cap(dpi, gray.shape, scale) / 72 / scale
    img = resize_to(gray, f)
    if pre:
        img = pre(img)
    with ThreadPoolExecutor(4) as pool:                # die vier Lesungen gleichzeitig (vor dem Lesen der Seiten)
        jobs = {rot: pool.submit(ocr_words, cv2.rotate(img, _ROTATE[rot]) if rot else img, scale * f, rot, LAGE_LESART, 3,
                                 cfg, threads, timeout=STAGE2_TIMEOUT) for rot in (0, 90, 180, 270)}
    menge = {}
    for rot, job in jobs.items():
        try:
            menge[rot] = quality([w for w in job.result() if (w.rot + rot) % 360 == 0])
        except OcrError:
            return None
    beste = max(menge, key=menge.get)
    zweite = max(q for r, q in menge.items() if r != beste)
    return beste if menge[beste] >= LAGE_MIN_ZEICHEN and menge[beste] >= LAGE_VORSPRUNG * zweite else None


def _lesedrehung(doc, rotations, threads, log=print):
    """Drehangaben, nach denen gelesen wird. Kopierer speichern Scans oft mit falschem /Rotate, und quer eingebundene Scans
    liegen in der Anzeige seitlich: Jede Seite würde erst sinnlos gelesen, dann gedreht wiederholt, und die Nachlese liefe
    weiter auf dem liegenden Bild (senkrechte Bereiche liest sie in beide Richtungen – Kopfstand-Wörter kämen dazu). Bis zu
    LAGE_PROBEN Stichproben aus den Seiten ohne echten Text (dort stimmt /Rotate). Ist die Lageerkennung (OSD) unsicher –
    auf Formularen und Tabellen mit wenig Fließtext –, entscheidet eine Leseprobe in allen vier Lagen (_lage_nach_lesung;
    eine sichere Meldung gilt ohne sie: geprüft hätte sie keine anders entschieden, kostete aber auf großen Buchseiten
    rund 10 s je Stichprobe). Sind sich mindestens zwei Stichproben einig und widerspricht keine – auch eine sicher
    aufrechte Seite widerspricht, eine unsichere nicht –, gilt die Drehung für alle diese Seiten; eine einzelne solche Seite
    nur nach der Leseprobe. Eine einzelne falsche Seite unter vielen fängt weiter _ocr_upright ab."""
    scans = [i for i, p in enumerate(doc) if p.rect.get_area() <= LAGE_MAX_PT2 and not p.get_text("words")]
    n = len(scans)
    if not n:
        return rotations
    proben = [scans[(2 * k + 1) * n // (2 * LAGE_PROBEN)] for k in range(LAGE_PROBEN)] if n >= LAGE_PROBEN else scans
    drehungen, gelesen = collections.Counter(), set()
    for i in proben:
        pix = doc[i].get_pixmap(dpi=LAGE_DPI, colorspace=pymupdf.csGRAY, alpha=False)
        gray = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, :pix.width]
        d = detect_orientation(gray, LAGE_DPI / 72, threads, sicher=True)[0]
        if d is None and has_ink(gray):
            d = _lage_nach_lesung(gray, LAGE_DPI / 72, threads)
            gelesen.add(d)
        drehungen[d] += 1
    gefunden = [(d, k) for d, k in drehungen.items() if d is not None]
    if len(gefunden) != 1 or not gefunden[0][0]:
        return rotations
    turn, k = gefunden[0]
    if k < 2 and not (len(proben) == 1 and turn in gelesen):
        return rotations
    log("  " + T("Hinweis: Die Drehangabe der Scan-Seiten passt nicht zum Text, gelesen wird um {grad}° gedreht.", grad=turn) + "\n")
    aus_scans = set(scans)
    return [(r - turn) % 360 if i in aus_scans else r for i, r in enumerate(rotations)]


def _rotate_pts(pts, img_rot, w, h):
    """Punkte des ungedrehten Bildes (Größe w x h) -> Punkte nach Drehung um img_rot gegen den Uhrzeigersinn
    (Umkehrung von _to_page)."""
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
    """Erkennt alle Wörter einer Seite. pool: Executor für Tesseract-Aufrufe. report: Fortschrittsmeldung
    (Fortschritt.melde für diese Seite) oder None.
    Seiten mit Drehangabe (/Rotate) werden so gelesen, wie sie angezeigt werden – Tesseract erkennt
    aufrechten Text deutlich besser als liegenden; schief eingescannte Seiten werden vorher gerade gedreht.
    Die Koordinaten werden danach zurückgerechnet."""
    gray = to_gray(pimg.rgb, pimg.scale)
    # Überwiegend dunkle Seite (helle Schrift auf dunklem Grund, z.B. Folien im dunklen Design): umkehren –
    # Tesseract liest dunkle Schrift auf hellem Grund zuverlässiger, und alle Varianten (nicht nur die
    # Nachlese dunkler Flächen) arbeiten dann wie auf einer normalen Seite. Vor dem Abdecken echten Texts,
    # damit auch dort weiß auf hellem Grund abgedeckt wird (sonst entstünden dunkle Kästen).
    if np.median(gray[::4, ::4]) < DARK_PAGE:
        gray = 255 - gray
        bg = float(np.median(gray[::4, ::4]))         # Grund auf Weiß strecken: weiße Ränder um Ausschnitte
        if bg > 0:                                     # sollen nicht als Rahmen wirken ("−1" würde zu "1")
            gray = cv2.convertScaleAbs(gray, alpha=255.0 / bg)
    if pimg.mask:
        whiten(gray, pimg.mask, pimg.scale)
    if not has_ink(gray):                              # nur echter Text: Geradestellen und Linien entfallen
        return [], {}
    img_rot = {90: 270, 180: 180, 270: 90}.get(pimg.rotation % 360, 0)   # Anzeige = gegen Uhrzeigersinn
    mask = pimg.mask
    if img_rot:
        h0, w0 = gray.shape[0] / pimg.scale, gray.shape[1] / pimg.scale   # ungedreht, in pt
        mask = [_bbox(_rotate_pts([(r[0], r[1]), (r[2], r[3])], img_rot, w0, h0)) for r in pimg.mask]
        gray = cv2.rotate(gray, _ROTATE[img_rot])

    def lesen():
        return _ocr_gray(pimg, gray, mask, img_rot, pool, threads, fast, report)
    if pimg.gleiche is None:
        words, weights, pimg.fraktur = lesen()
    else:
        # Alles, wovon das Ergebnis abhängt: das Bild nach dem Abdecken, seine Lage und was das Lesen außerdem nutzt
        key = (hashlib.blake2b(gray, digest_size=16).digest(), gray.shape, pimg.scale, img_rot, fast, pimg.kurz,
               pimg.fraktur_modus, tuple(pimg.bilder), _mask_size(mask))
        words, weights, pimg.fraktur = pimg.gleiche.lies(key, lesen)
    return words, weights


def _ocr_gray(pimg, gray, mask, img_rot, pool, threads, fast, report):
    """Hauptteil von ocr_page: gray ist das aufrecht gestellte Seitenbild mit abgedecktem echtem Text, mask dessen
    Rechtecke in dieser Lage. -> (Wörter in ungedrehten Seitenkoordinaten, Gewichte, Fraktur-Bereiche)"""
    # Schräglage vor der Linienentfernung ausgleichen (schiefe Linien würden sonst nicht als Linien erkannt)
    scale = pimg.scale
    shown_h, shown_w = gray.shape[0] / scale, gray.shape[1] / scale     # Anzeige in pt (vor dem Geradestellen)
    angle = estimate_skew(gray, scale)
    back = None
    if abs(angle) >= DESKEW_MIN:
        # Drehen in Erkennungsauflösung – bei niedrig aufgelösten Scans würde die Drehung kleine Schrift
        # sonst zusätzlich verwischen
        h, w = gray.shape[:2]
        # Zielfläche um die gedrehten Ecken erweitern – sonst fehlen Text in den Seitenecken
        a = np.radians(abs(angle))
        cw, ch = w * np.cos(a) + h * np.sin(a), w * np.sin(a) + h * np.cos(a)
        f = max(1.0, _cap(MAIN_DPI, gray.shape, scale) / 72 / scale)
        f = min(f, (RENDER_MPIXELS * 1e6 / (cw * ch)) ** 0.5)       # Großformat: Speichergrenze einhalten
        W, H = int(np.ceil(cw * f)), int(np.ceil(ch * f))
        turn = cv2.getRotationMatrix2D((w / 2, h / 2), angle, f)     # drehen und vergrößern in einem Schritt
        turn[:, 2] += (W / 2 - w / 2, H / 2 - h / 2)
        gray = cv2.warpAffine(gray, turn, (W, H), flags=cv2.INTER_CUBIC, borderValue=255)
        back = cv2.invertAffineTransform(turn)          # Erkennungspixel -> ursprüngliche Pixel
        back_scale = scale                              # (Rückrechnung in Pixeln des Originals)
        scale *= f
    gray = remove_lines(despeckle(gray, scale), scale)
    if not has_ink(gray):
        return [], {}, []
    if _heller_grund(gray):
        gray = normalize_background(gray)
    # Bilder als eigene Bereiche nur, wenn ihre Lage in Seitenkoordinaten gilt (Seite weder gedreht noch gerade-
    # gestellt); sonst liest die Fraktur-Nachlese die ganze Seite
    bilder = pimg.bilder if not img_rot and back is None else None
    fraktur = []
    words, weights = _ocr_upright(gray, scale, mask, pool, threads, fast, report, bilder, fraktur,
                                  pimg.fraktur_modus, pimg.kurz)
    whole = (0, 0, pimg.rgb.shape[1] / pimg.scale, pimg.rgb.shape[0] / pimg.scale)   # ungedrehte Seite in pt
    fraktur = fraktur if bilder is not None else [whole] if fraktur else []
    if back is not None:                               # zurück in die schiefe Lage des Scans
        for w in words:
            w.x0, w.y0, w.x1, w.y1 = _affine_box((w.x0, w.y0, w.x1, w.y1), back, scale, back_scale)
            if w.lbox:
                w.lbox = _affine_box(w.lbox, back, scale, back_scale)
    if img_rot:                                        # zurück in ungedrehte Seitenkoordinaten
        hd, wd = shown_h, shown_w
        for w in words:
            w.x0, w.y0, w.x1, w.y1 = _bbox(_to_page([(w.x0, w.y0), (w.x1, w.y1)], img_rot, wd, hd))
            w.rot = (w.rot - img_rot) % 360
            if w.lbox:
                w.lbox = _bbox(_to_page([(w.lbox[0], w.lbox[1]), (w.lbox[2], w.lbox[3])], img_rot, wd, hd))
    return words, weights, fraktur


class GleicheSeiten:
    """Ergebnisse der Seiten eines Dokuments, die nach dem Abdecken des echten Texts gleich aussehen: Auf reinen
    Textfolien bleibt oft nur das Logo der Vorlage übrig (zwei Foliensätze: 36 von 60 und 24 von 56 Folien). Solche
    Seiten werden einmal gelesen – das Ergebnis hängt nur vom Bild und den Angaben im Schlüssel ab. Liest gerade eine
    andere Seite dasselbe Bild, wartet die Seite darauf (bei ihrem Scheitern liest sie selbst)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.ergebnisse = {}                           # Schlüssel -> Future mit (Wörter, Gewichte, Fraktur-Bereiche)
        self.treffer = 0

    def lies(self, key, lesen):
        """Ergebnis für key; lesen() ermittelt es, wenn es noch nicht vorliegt. Jeder Aufrufer bekommt eigene Wörter
        (das Einfügen in die PDF verändert sie)."""
        while True:
            with self.lock:
                fut = self.ergebnisse.get(key)
                first = fut is None
                if first:
                    fut = self.ergebnisse[key] = Future()
            if first:
                try:
                    result = lesen()
                except BaseException:
                    with self.lock:
                        del self.ergebnisse[key]
                    fut.set_result(None)
                    raise
                fut.set_result(result)
                break
            result = fut.result()
            if result is not None:
                with self.lock:
                    self.treffer += 1
                break
        words, weights, fraktur = result
        return [dataclasses.replace(w) for w in words], dict(weights), list(fraktur)


PADDLE_VAR = 30               # Variante der Wörter, die im Folienmodus von PaddleOCR stammen
FORMEL_VAR = 33               # Variante der Wörter einer erkannten Formel (PP-FormulaNet, lesbarer Text)
FORMEL_TEXT_ANTEIL = 0.6      # so viele Buchstaben im Formelbereich in gültigen Wörtern (ab 4 Buchstaben): dort steht Text
FORMEL_DECKUNG = 0.75         # so viel einer alten Zeile im Formelbereich in der Formel: sie weicht (s. _formeln_einsetzen)
FORMEL_DECKUNG_MIN = 0.4      # ... oder so viel, wenn sie zu den der Formel ähnlichsten Zeilen gehört
FORMEL_ZEILE_BLEIBT = 5       # kürzere Bruchstücke (Zeichen) weichen immer
FORMEL_ZEICHEN_BREIT = 1.2    # ohne Gegenstück: je Zeichen höchstens so breit wie die Zeichen der alten Lesung im Bereich
FORMEL_LAGE_MIN = 0.3         # so viel einer Formelzeile (Zeichen) muss die alte Lesung treffen, damit ihre Wörter dort liegen
FORMELN_AUF_ZEICHNUNG = False # Formelerkennung auch auf Textseiten mit gezeichneter Handschrift (Notiz-App über Folien):
                              # las dort vor allem Unsinn ("0,", Pfeile im Leeren; Stichprobe der Runde 2026-12-03h)
FORMEL_FLACH_GLEICH = 0.8     # eine flache Formel (folienmodus.formel_flach), die die alte Lesung so weit wiederholt: diese bleibt,
FORMEL_FLACH_VOLL = 0.9       # ... wenn ihr nicht mehr Zeichen fehlen (in Ziffern zerfallene alte Lesung: die Formel gilt)
FORMEL_ZAHL_ZIFFERN = 4       # Zahlen mit so vielen Ziffern ...
FORMEL_ZAHL_GLEICH = 0.75     # ... schreibt die Formel wie der Zeilenleser, wenn dessen Zahl dort so weit dieselben Ziffern hat
_FORMEL_ZAHL = re.compile(r"(?<![\w.,])\d(?:[\d.,]*\d)?[°%]?(?![\w.,])")
FRAKTUR_OHNE_PADDLE = True    # Folienmodus: in Fraktur-Bereichen keine Lesungen von PaddleOCR
FRAKTUR_VERSUCH_VORTEIL = 1.25  # … außer in nur versuchsweise so gelesenen Bildern, wenn PaddleOCR dort mehr als das
                                # So-fache an gültigem Text liest (_fraktur_ohne_paddle). Der einzige Fall im
                                # Entwicklungssatz hat das 2,07-fache; die Marge über 1 ist Vorsicht für echte Fraktur,
                                # die sich mangels Vorlagen nicht nachmessen ließ (dort bleibt es beim bisherigen Verhalten)


def ocr_page_folie(pimg, pool, threads=1, fast=False, dienst=None, small=None, report=None):
    """Folienmodus: Erkennung wie ocr_page, dazu PaddleOCR (folienmodus.Lesedienste) auf der Seite in 200 dpi
    (small, eigens gerendert – aus dem 400-dpi-Bild verkleinert ginge feinste Schrift verloren) mit abgedecktem
    echtem Text, in Anzeige-Ausrichtung, zugeschnitten auf die Tinte ohne Folienvorlage (folienmodus.tinten_rahmen);
    beide Lesungen werden Wort für Wort abgeglichen (folienmodus.abgleich).
    Eine Seite ohne Bildinhalt, ohne Antwort von PaddleOCR oder mit Fehler bleibt beim Ergebnis von ocr_page; war diese
    Lesung verkürzt (pimg.kurz), weil PaddleOCR mitlesen sollte, wird die volle nachgeholt.
    report: Fortschrittsmeldung (Teile "s1", "s2" wie ocr_page, dann "f", "p", "v": Warten auf und Lesen mit den
    Lesediensten für Formeln, PaddleOCR und PaddleOCR-VL, siehe Fortschritt)."""
    report = report or (lambda *a, **k: None)
    words, weights = ocr_page(pimg, pool, threads, fast, report)
    if pimg.leicht is not None and not pimg.kurz:
        # Die großen Arbeitsbilder sind frei, und gelesen wird nicht noch einmal (das nur bei verkürzter Lesung): Während
        # diese Seite auf die Lesedienste wartet, kann schon die nächste gelesen werden (_process_doc)
        pimg.leicht()

    def ohne_paddle():
        if not pimg.kurz or _aborted.is_set():         # (abgebrochen: nichts mehr nachholen)
            return words, weights
        pimg.kurz = False
        return ocr_page(pimg, pool, threads, fast, report)
    if small is None:
        return ohne_paddle()
    rgb = small.rgb
    whiten(rgb, small.mask, small.scale)
    px_per_pt = small.scale
    img_rot = {90: 270, 180: 180, 270: 90}.get(pimg.rotation % 360, 0)   # wie in ocr_page
    lage = folienmodus.text_lage(words)                # falsches /Rotate: PaddleOCR folgt der Lage des gelesenen Texts
    if lage is not None:
        img_rot = lage
    if img_rot:
        rgb = cv2.rotate(rgb, _ROTATE[img_rot])
    quer = rgb.shape[1] > rgb.shape[0]                 # Anzeige im Querformat: Folie
    tinte = has_ink(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY))
    lohnt = tinte and not pimg.nur_formeln and folienmodus.lohnt(words, quer, pimg.scale * 72)
    mit_vl = tinte and pimg.vl and not pimg.nur_formeln
    if not lohnt and not (tinte and pimg.formeln) and not mit_vl:
        return ohne_paddle()
    rahmen = None if img_rot else folienmodus.tinten_rahmen(rgb, px_per_pt, small.vorlage)
    formeln = _formeln_lesen(dienst, rgb, rahmen, px_per_pt, img_rot, pimg, report) if tinte and pimg.formeln else []
    vl_bild = rgb if mit_vl else None                 # (bleibt für PaddleOCR-VL, das zuletzt liest; rgb wird vorher frei)

    def fertig(words, weights):                       # erkannte Formeln, dann Blöcke von PaddleOCR-VL einsetzen – VL zuletzt:
        words, weights = _formeln_einsetzen(words, weights, formeln)   # es liest nur, was diese Lesung ersetzen könnte
        vl = _vl_lesen(dienst, vl_bild, rahmen, px_per_pt, img_rot, pimg, report, words) if mit_vl else []
        return _vl_einsetzen(words, weights, vl)
    if not lohnt:
        return fertig(*ohne_paddle())
    report("p", 0.0, T("wartet auf PaddleOCR"))
    t_req, t_begin = time.perf_counter(), []

    def beginnt(ort="cpu"):                            # (ort "gpu": folienmodus.ZeilenDienstGPU)
        t_begin.append(time.perf_counter())
        report("p", 0.0, T("PaddleOCR liest"), uhr=True, ort=ort)
    lines = dienst.lies(rgb[rahmen[1]:rahmen[3], rahmen[0]:rahmen[2]] if rahmen else rgb, beginnt=beginnt)
    t_end = time.perf_counter()
    ZEITEN.add("p_warten", (t_begin[0] if t_begin else t_end) - t_req)
    ZEITEN.add("p", t_end - (t_begin[0] if t_begin else t_end))
    if lines is None:
        return fertig(*ohne_paddle())
    report("p", 1.0, T("Lesungen abgleichen"))
    paddle = folienmodus.paddle_woerter(lines, px_per_pt)
    if rahmen:
        paddle = folienmodus.aus_zuschnitt(paddle, rahmen, px_per_pt, rgb)
    if not img_rot:
        paddle = _paddle_entzerrt(paddle, rgb, pimg.bilder, px_per_pt, dienst)
    del rgb, small
    if img_rot:                                        # zurück in ungedrehte Seitenkoordinaten
        w_pt, h_pt = pimg.rgb.shape[1] / pimg.scale, pimg.rgb.shape[0] / pimg.scale
        shown_w, shown_h = (h_pt, w_pt) if img_rot in (90, 270) else (w_pt, h_pt)
        for p in paddle:
            r = p.rect
            p.rect = pymupdf.Rect(_bbox(_to_page([(r.x0, r.y0), (r.x1, r.y1)], img_rot, shown_w, shown_h)))
            p.rot = (p.rot - img_rot) % 360
    fraktur = _fraktur_ohne_paddle(pimg.fraktur, paddle, words)
    if FRAKTUR_OHNE_PADDLE and fraktur:               # Fraktur liest das Fraktur-Modell, PaddleOCR kennt sie nicht
        paddle = [p for p in paddle
                  if not any(pymupdf.Rect(r).contains((p.rect.tl + p.rect.br) / 2) for r in fraktur)]
    tess = [folienmodus.Lesung(w.text, pymupdf.Rect(w.x0, w.y0, w.x1, w.y1), "T", w.conf, w.support, wort=w)
            for w in words]
    pimg.einig = _einigkeit(paddle, tess)
    out, t_abgleich = [], time.perf_counter()
    # Auf Folien zählt, wo PaddleOCR nichts gefunden hat; in Fraktur liest es gar nicht, Dokumentseiten bleiben unberührt
    gesehen = None
    if quer and not fraktur:
        gesehen = pymupdf.Rect(*(v / px_per_pt for v in rahmen)) if rahmen else pymupdf.Rect(-1e6, -1e6, 1e6, 1e6)
    for k, m in enumerate(folienmodus.abgleich(paddle, tess, gesehen=gesehen)):
        if m.wort is not None:
            out.append(m.wort)
            continue
        # Leserichtung und Platz in der Lesereihenfolge vom ersetzten Programm-Wort (sonst ordnet
        # reading_order das Wort neben das nächste Wort derselben Zeile ein)
        ref = next((t.wort for t in m.ersetzt if t.wort is not None), None)
        rot = ref.rot if ref is not None and m.rot and ref.rot else m.rot
        order = ref.order + (k,) if ref is not None and ref.order is not None else None
        r = m.rect
        out.append(Word(m.text, 100 * m.wert, r.x0, r.y0, r.x1, r.y1, rot, PADDLE_VAR, ("P",), None, order, 1))
    if pimg.mask:                                      # auch PaddleOCR liest Reste des Abdeckens (s. plausible)
        echt = np.asarray(pimg.mask, float).reshape(-1, 4)
        out = [w for w in out if w.var != PADDLE_VAR or not _abdeckungsrest(w.x0, w.y0, w.x1, w.y1, echt)]
    _fix_micro(out)
    ZEITEN.seit("abgleich", t_abgleich)
    return fertig(out, weights)


def _formeln_lesen(dienst, rgb, rahmen, px_per_pt, img_rot, pimg, report):
    """Formelbereiche der Seite (PaddleOCR: PP-DocLayout findet sie, PP-FormulaNet liest sie als LaTeX) -> (Formeln
    [(Zeilen lesbaren Texts, Rechteck, Wert, flach)] in Anzeige-Koordinaten (pt, gedreht wie das Bild für PaddleOCR),
    Lage)."""
    report("f", 0.0, T("wartet auf die Formelerkennung"))
    t0 = time.perf_counter()
    roh = dienst.formeln(rgb[rahmen[1]:rahmen[3], rahmen[0]:rahmen[2]] if rahmen else rgb,
                         beginnt=lambda ort: report("f", 0.0, T("Formeln lesen"), uhr=True, ort=ort))
    ZEITEN.seit("formeln", t0)
    if not roh:
        return []
    ox, oy = (rahmen[0], rahmen[1]) if rahmen else (0, 0)
    out = []
    for latex, wert, box in folienmodus.formeln_auswaehlen(roh):
        zeilen = folienmodus.formel_text(latex)
        if zeilen:
            out.append((zeilen, pymupdf.Rect((box[0] + ox) / px_per_pt, (box[1] + oy) / px_per_pt,
                                             (box[2] + ox) / px_per_pt, (box[3] + oy) / px_per_pt), wert,
                        folienmodus.formel_flach(latex)))
    w0, h0 = pimg.rgb.shape[1] / pimg.scale, pimg.rgb.shape[0] / pimg.scale       # ungedreht, in pt
    return out, (img_rot, w0, h0)


def _zahlen_vom_zeilenleser(zeilen, alte):
    """Lange Zahlen liest der Zeilenleser sicherer als PP-FormulaNet (handschriftliche Rechnungen: "34.690" für "34,60°",
    "0.9328" für "0,4328" – Ziffern verwechselt, Dezimalkomma als Punkt): Steht unter den ersetzten Wörtern eine Zahl mit
    fast denselben Ziffern (FORMEL_ZAHL_GLEICH), gilt ihre Schreibweise. Kurze Zahlen bleiben ("√29", "5²") – außer dem
    Dezimalpunkt: Schreibt der Zeilenleser genau diese Zahl mit Komma, gilt das Komma ("2.16/52" für "2,16/52")."""
    def ziffern(x):
        return "".join(c for c in x if c.isdigit())
    zahlen = [m.group() for t in alte for m in _FORMEL_ZAHL.finditer(t)]
    vorrat = [x for x in zahlen if len(ziffern(x)) >= FORMEL_ZAHL_ZIFFERN]
    kurz = [x for x in zahlen if len(ziffern(x)) < FORMEL_ZAHL_ZIFFERN and "," in x]

    def tauschen(m):
        x = m.group()
        if len(ziffern(x)) < FORMEL_ZAHL_ZIFFERN:
            k = next((k for k, v in enumerate(kurz) if "." in x and v.replace(",", ".") == x), None)
            return x if k is None else kurz.pop(k)
        if not vorrat:
            return x
        wahl = max(range(len(vorrat)), key=lambda k: difflib.SequenceMatcher(None, ziffern(x), ziffern(vorrat[k]),
                                                                             autojunk=False).ratio())
        if difflib.SequenceMatcher(None, ziffern(x), ziffern(vorrat[wahl]), autojunk=False).ratio() < FORMEL_ZAHL_GLEICH:
            return x
        return vorrat.pop(wahl)
    return [_FORMEL_ZAHL.sub(tauschen, z) for z in zeilen] if vorrat or kurz else zeilen


_LAGE_GLEICH = str.maketrans({"−": "-", "–": "-", "—": "-", "·": "*", "⋅": "*", "×": "*", "∗": "*", "’": "'", "′": "'",
                              "∆": "Δ"})
FORMEL_ABGLEICH_MIN = 4       # Wert eines örtlichen Abgleichs (Treffer 2, Fehler/Lücke -1), ab dem eine alte Zeile dort liegt
FORMEL_ABGLEICH_ZELLEN = 1_500_000   # größere Abgleiche (Zeichen alt x Formel) nur noch mit difflib


def _formel_abgleich(f, a, a_zeile):
    """Welche alten Zeichen zu welchen Formelzeichen gehören: jede alte Zeile für sich als zusammenhängendes Stück
    (örtlicher Abgleich nach Smith-Waterman) in der Formel gesucht, das beste Stück zuerst; vergebene Zeichen treffen danach
    nichts mehr, und der Rest einer Zeile wird wieder gesucht. difflib nahm vorher das längste gemeinsame Stück zuerst und
    legte so ein mehrfach vorkommendes auf das falsche Vorkommen ("X_NP = X₁ + s_(P1 - NP) · cos (t_(P1 - NP))": s_(P1 - NP)
    auf das zweite P1 - NP; Regressionssatz sose26_1 S.104) – und Zähler, Hauptzeile und Nenner eines Bruchs stehen in der
    Formel nicht in der Reihenfolge der alten Zeilen. -> [[(Formelzeichen, altes Zeichen)] je Stück]"""
    if len(f) * len(a) > FORMEL_ABGLEICH_ZELLEN:
        return [[(m.a + d, m.b + d) for d in range(m.size)]
                for m in difflib.SequenceMatcher(None, f, a, autojunk=False).get_matching_blocks()]
    zeilen = {}
    for ai, z in enumerate(a_zeile):
        zeilen.setdefault(z, []).append(ai)
    f_frei, a_frei = [True] * len(f), [True] * len(a)
    m = len(f)

    def oertlich(idx):
        s = [a[i] if a_frei[i] else None for i in idx]
        ff = [c if fr else "\0" for c, fr in zip(f, f_frei)]
        vor, rueck, best = [0] * (m + 1), [], (0, 0, 0)
        for i, c in enumerate(s, 1):
            jetzt, r = [0] * (m + 1), bytearray(m + 1)
            for j in range(1, m + 1):
                d = vor[j - 1] + (2 if c is not None and c == ff[j - 1] else -1)
                u, lk = vor[j] - 1, jetzt[j - 1] - 1
                if d >= u and d >= lk:
                    h, wo = d, 1
                elif u >= lk:
                    h, wo = u, 2
                else:
                    h, wo = lk, 3
                if h > 0:
                    jetzt[j], r[j] = h, wo
                    if h > best[0]:
                        best = (h, i, j)
            rueck.append(r)
            vor = jetzt
        h, i, j = best
        paare = []
        while i > 0 and j > 0 and rueck[i - 1][j]:
            wo = rueck[i - 1][j]
            if wo == 1:
                if s[i - 1] is not None and s[i - 1] == ff[j - 1]:
                    paare.append((j - 1, idx[i - 1]))
                i, j = i - 1, j - 1
            elif wo == 2:
                i -= 1
            else:
                j -= 1
        return h, paare[::-1]
    stapel = []
    for z, idx in zeilen.items():
        h, paare = oertlich(idx)
        if h >= FORMEL_ABGLEICH_MIN:
            heapq.heappush(stapel, (-h, z, paare))
    out = []
    while stapel:
        _, z, paare = heapq.heappop(stapel)
        if all(f_frei[fi] and a_frei[ai] for fi, ai in paare):
            out.append(paare)
            for fi, ai in paare:
                f_frei[fi] = a_frei[ai] = False
        h, paare = oertlich(zeilen[z])                  # vergeben inzwischen: neu; sonst der Rest der Zeile
        if h >= FORMEL_ABGLEICH_MIN:
            heapq.heappush(stapel, (-h, z, paare))
    return out


def _lagezeichen(text):
    """Vergleichsform für die Lage der Formelwörter: NFKC (x₁ -> x1, ² -> 2), klein, ohne Leerzeichen."""
    return "".join(unicodedata.normalize("NFKC", text).translate(_LAGE_GLEICH).lower().split())


def _formel_zeile_verteilt(worte, r, cw=None):
    """Formelwörter nach Zeichenzahl über die Breite von r verteilt, mittig in der Höhe (Brüche und Vektoren sind hoch;
    die Textebene setzt die Schrift auf die Unterkante, so hoch, wie die Breite erlaubt: GlyphLessFont, ein Zeichen =
    0,5 em), je Zeichen höchstens cw breit (sonst lag ein einzelnes "↓" über der ganzen Breite des Formelbereichs) und dann
    links. Nur noch, wo die alte Lesung zu wenig von der Zeile trifft (_formel_lagen)."""
    zeichen = sum(len(w) for w in worte) + len(worte) - 1
    schritt = r.width / max(zeichen, 1)
    if cw:
        schritt = min(schritt, cw)
    band = min(r.height, 2 * schritt)
    y0, y1 = (r.y0 + r.y1 - band) / 2, (r.y0 + r.y1 + band) / 2
    out, x = [], r.x0
    for text in worte:
        out.append(pymupdf.Rect(x, y0, x + len(text) * schritt, y1))
        x += (len(text) + 1) * schritt
    return out


def _formel_lagen(zeilen, alte):
    """Wo jedes Formelwort steht – PP-FormulaNet sagt es nicht, die ersetzten Wörter des Zeilenlesers schon: Zeichen für
    Zeichen abgeglichen (difflib) liegt ein Formelwort über den alten Zeichen, die es trifft; ein Wort, das dabei leer
    ausgeht, aber genau einmal unter den übrigen alten Zeichen steht, liegt dort (der Nenner "2" eines Bruchs: Die alte
    Lesung hat ihn als eigene Zeile unter "= 370", die Formel davor). Nicht getroffene Zeichen am Rand verlängern ein Wort
    bis an seine Nachbarn; Wörter ohne Gegenstück (Bruchstrich als "/", Klammern, anders gelesene Zeichen) liegen zwischen
    ihren Nachbarn – in einer Lücke derselben Zeile verteilt, sonst mittig zwischen ihnen. Vorher verteilten sich die Wörter
    nach Zeichenzahl über die Breite des Formelbereichs und lagen sichtbar neben ihren Zeichen (Stichprobe der Runde
    2026-12-03h: 11 von 40 Stellen). alte: [(Wort, Box)] in Leserichtung, Anzeige-Koordinaten. -> je Zeile [Rect je Wort]
    oder None (trifft weniger als FORMEL_LAGE_MIN: dann _formel_zeile_verteilt). alte: [(Wort, Box, alte Zeile)]."""
    def vereint(bs):
        return pymupdf.Rect(min(b.x0 for b in bs), min(b.y0 for b in bs), max(b.x1 for b in bs), max(b.y1 for b in bs))

    def nebeneinander(a, b):                            # quer überlappend: dieselbe Zeile
        return min(a.y1, b.y1) > max(a.y0, b.y0)
    a_text, a_box, a_zeile = [], [], []
    for w, b, z in alte:
        n = _lagezeichen(w.text)
        a_text.append(n)
        a_zeile += [z] * len(n)
        a_box += [pymupdf.Rect(b.x0 + k * b.width / len(n), b.y0, b.x0 + (k + 1) * b.width / len(n), b.y1)
                  for k in range(len(n))]
    a_text = "".join(a_text)
    worte = [z.split() for z in zeilen]
    laenge = [[len(_lagezeichen(t)) for t in ws] for ws in worte]
    f_text, f_wo = [], []
    for j, ws in enumerate(worte):
        for k, t in enumerate(ws):
            f_text.append(_lagezeichen(t))
            f_wo += [(j, k, i) for i in range(laenge[j][k])]
    f_text = "".join(f_text)
    bloecke = collections.defaultdict(lambda: collections.defaultdict(list))   # (Zeile, Wort) -> Block -> [(i, alt)]
    if a_text and f_text:
        for nr, paare in enumerate(_formel_abgleich(f_text, a_text, a_zeile)):
            for fi, ai in paare:
                j, k, i = f_wo[fi]
                bloecke[(j, k)][nr].append((i, ai))
    # je Wort der Block mit den meisten seiner Zeichen, dazu Zeichen anderer Blöcke dicht daneben (nicht weiter als das
    # Wort lang ist) – ein einzelnes gleiches Zeichen weit weg wäre Zufall
    def haufen(zs):
        """Die dicht beieinander liegenden Zeichen eines Worts (der größte Haufen): Liest der Zeilenleser zwei Aufgaben
        als eine Zeile, überspringt der örtliche Abgleich die Lücke dazwischen ("18x)" bekam das x von "c) x - y", die
        Box wurde 200 pt breit)."""
        zs = sorted(zs, key=lambda z: a_box[z[1]].x0)
        breite = sorted(a_box[a].width for _, a in zs)[len(zs) // 2]
        hs = [[zs[0]]]
        for z in zs[1:]:
            v, b = a_box[hs[-1][-1][1]], a_box[z[1]]
            if b.x0 - v.x1 > 2 * breite or not nebeneinander(v, b):
                hs.append([z])
            else:
                hs[-1].append(z)
        return sorted(max(hs, key=len))
    kern = {}
    for (j, k), bl in bloecke.items():
        zs = haufen(max(bl.values(), key=len))
        b = vereint([a_box[a] for _, a in zs])
        weit = max(0, laenge[j][k] - len(zs)) * b.width / len(zs)   # so weit, wie dem Wort noch Zeichen fehlen
        zs = sorted(z for v in bl.values() for z in v
                    if b.x0 - weit <= (a_box[z[1]].x0 + a_box[z[1]].x1) / 2 <= b.x1 + weit and nebeneinander(a_box[z[1]], b))
        kern[(j, k)] = zs
    # Wörter ohne Treffer: Steht ihr Kern (Buchstaben und Ziffern, "(1;" -> "1"; ohne solche das ganze Wort, "=") genau
    # einmal unter den übrigen alten Zeichen, liegen sie dort – Einträge eines Vektors liest der Zeilenleser zeilenweise
    # ("1 3" über "2 4" für "(1; 2) + (3; 4)"), einzelne Zeichen sind für den örtlichen Abgleich zu wenig
    benutzt = {a for zs in kern.values() for _, a in zs}
    for j, ws in enumerate(worte):
        for k, t in enumerate(ws):
            n = _lagezeichen(t)
            if (j, k) in kern or not n:
                continue
            wo = [i for i, c in enumerate(n) if c.isalnum()] or list(range(len(n)))
            kurz = "".join(n[i] for i in wo)
            stellen = [s for s in range(len(a_text) - len(kurz) + 1)
                       if a_text.startswith(kurz, s) and not benutzt.intersection(range(s, s + len(kurz)))]
            if len(stellen) == 1:
                kern[(j, k)] = [(i, stellen[0] + q) for q, i in enumerate(wo)]
                benutzt.update(range(stellen[0], stellen[0] + len(kurz)))
    out = []
    for j, ws in enumerate(worte):
        anker = [k for k in range(len(ws)) if (j, k) in kern]
        getroffen = sum(len(kern[(j, k)]) for k in anker)
        if not sum(laenge[j]) or getroffen < max(2, FORMEL_LAGE_MIN * sum(laenge[j])):
            out.append(None)
            continue
        kerne = {k: vereint([a_box[a] for _, a in kern[(j, k)]]) for k in anker}
        boxen = [None] * len(ws)
        for nr, k in enumerate(anker):                  # um nicht getroffene Randzeichen verlängern, bis an die Nachbarn
            b, zs = kerne[k], kern[(j, k)]
            cw = b.width / max(1, zs[-1][0] - zs[0][0] + 1)
            x0, x1 = b.x0 - zs[0][0] * cw, b.x1 + (laenge[j][k] - 1 - zs[-1][0]) * cw
            if nr and nebeneinander(kerne[anker[nr - 1]], b) and kerne[anker[nr - 1]].x1 <= b.x0:
                x0 = max(x0, kerne[anker[nr - 1]].x1)
            if nr + 1 < len(anker) and nebeneinander(kerne[anker[nr + 1]], b) and kerne[anker[nr + 1]].x0 >= b.x1:
                x1 = min(x1, kerne[anker[nr + 1]].x0)
            boxen[k] = pymupdf.Rect(x0, b.y0, x1, b.y1)
        cw = sum(kerne[k].width for k in anker) / max(1, sum(len(kern[(j, k)]) for k in anker))
        hoehe = sorted(kerne[k].height for k in anker)[len(anker) // 2]
        k = 0
        while k < len(ws):
            if boxen[k] is not None:
                k += 1
                continue
            e = k
            while e < len(ws) and boxen[e] is None:
                e += 1
            vor = boxen[k - 1] if k else None
            nach = boxen[e] if e < len(ws) else None
            n = [max(1, laenge[j][i]) for i in range(k, e)]
            noetig = (sum(n) + len(n) + 1) * cw            # mit je einem Zeichen Abstand
            if vor is not None and nach is not None and nebeneinander(vor, nach) and nach.x0 - vor.x1 >= 0.5 * noetig:
                x0, x1 = vor.x1, nach.x0                    # Lücke in derselben Zeile
                y0, y1 = max(vor.y0, nach.y0), min(vor.y1, nach.y1)
            else:
                if vor is not None and nach is not None:    # z.B. "/" zwischen Zähler und Nenner
                    cx = (vor.x1 + nach.x0) / 2
                    cy = (vor.y0 + vor.y1 + nach.y0 + nach.y1) / 4
                    x0, x1 = cx - noetig / 2, cx + noetig / 2
                elif vor is not None:
                    cy = (vor.y0 + vor.y1) / 2
                    x0, x1 = vor.x1, vor.x1 + noetig
                else:
                    cy = (nach.y0 + nach.y1) / 2
                    x0, x1 = nach.x0 - noetig, nach.x0
                y0, y1 = cy - hoehe / 2, cy + hoehe / 2
            schritt = (x1 - x0) / (sum(n) + len(n) + 1)
            x = x0 + schritt
            for i in range(k, e):
                boxen[i] = pymupdf.Rect(x, y0, x + n[i - k] * schritt, y1)
                x += (n[i - k] + 1) * schritt
            k = e
        out.append(boxen)
    return out


# Aufgabenmarke am Zeilenanfang ("c)", "2.", "(b)"): Die Layout-Erkennung nimmt sie oft in den Formelbereich, PP-FormulaNet
# liest sie selten mit ("c) ∫f(x)dx = 0" -> "∫₋₂² f(x) dx = 0"; Stichprobe der Runde 2026-12-03h)
_AUFGABE = re.compile(r"^\(?[a-zA-Z0-9]{1,2}[).]$")
_FORMEL_MARKE = re.compile(r"^\(?\w{1,2}[).]")    # die Formel hat ihre Marke selbst gelesen ("(b) |x - 1| < 3x + 2")


def _kompakt(text):
    """Vergleichsform: Ziffern und Buchstaben (x² -> x2), ohne Leerzeichen und Klammern."""
    return "".join(c for c in unicodedata.normalize("NFKC", text).lower() if c.isalnum())


def _formeln_einsetzen(words, weights, formeln):
    """Erkannte Formeln an die Stelle der Wörter setzen, die das Programm und PaddleOCR in ihrem Bereich gelesen haben
    (dort meist zerlegt: "√52+2=√23LE" statt "√(5² + 2²) = √29") – Zeile für Zeile: Liest PP-FormulaNet aus einem Bereich
    mit mehreren Zeilen weniger Zeilen, als das Programm dort fand (die Layout-Erkennung fasst Aufgaben a) b) c) manchmal
    zusammen), ersetzt jede Formelzeile nur die alte Zeile, der sie am meisten gleicht; die übrigen bleiben. Steht im
    Bereich Text – die gelesenen Buchstaben liegen überwiegend in gültigen Wörtern –, hat die Layout-Erkennung Schrift für
    eine Formel gehalten, und die Lesung bleibt. Eine flache Formel (ohne Bruch, Wurzel, Hoch-/Tiefstellung …) ersetzt
    die alte Lesung nur, wenn diese anderes sagt (FORMEL_FLACH_GLEICH) oder Zeichen verloren hat (FORMEL_FLACH_VOLL; "360 5 7
    2 1" für "R = 570 - 210 = 360"): Solche Zeilen liest der Zeilenleser sonst ebenso, die Ziffern handschriftlicher
    Rechnungen meist sicherer ("5823900 Meter" statt "5823900Mter")."""
    if not formeln or not formeln[0]:
        return words, weights
    formeln, (img_rot, w0, h0) = formeln
    shown_w, shown_h = (h0, w0) if img_rot in (90, 270) else (w0, h0)

    def hin(w):                                        # Wort -> Box in Anzeige-Koordinaten
        return pymupdf.Rect(_bbox(_rotate_pts([(w.x0, w.y0), (w.x1, w.y1)], img_rot, w0, h0))) if img_rot else \
            pymupdf.Rect(w.x0, w.y0, w.x1, w.y1)

    def zurueck(r):
        return _bbox(_to_page([(r[0], r[1]), (r[2], r[3])], img_rot, shown_w, shown_h)) if img_rot else tuple(r)
    rot = (-img_rot) % 360
    out = list(words)
    for i, (zeilen, rect, wert, flach) in enumerate(formeln):
        drin = [(w, hin(w)) for w in out]
        drin = [(w, b) for w, b in drin if rect.contains((b.tl + b.br) / 2)]
        buchstaben = sum(sum(c.isalpha() for c in w.text) for w, _ in drin)
        gueltig = sum(sum(c.isalpha() for c in w.text) for w, _ in drin
                      if len(lexicon.core_of(w.text)) >= 4 and lexicon.is_valid(w.text))
        if buchstaben >= 12 and gueltig >= FORMEL_TEXT_ANTEIL * buchstaben:
            continue
        # alte Zeilen im Bereich (nach der Mitte in Anzeige-Koordinaten)
        alt_zeilen = []
        hoehe = sorted(b.height for _, b in drin)[len(drin) // 2] if drin else 0
        for w, b in sorted(drin, key=lambda x: (x[1].y0 + x[1].y1) / 2):
            m = (b.y0 + b.y1) / 2
            if alt_zeilen and abs(m - alt_zeilen[-1][0]) <= 0.5 * hoehe:
                alt_zeilen[-1][1].append((w, b))
            else:
                alt_zeilen.append([m, [(w, b)]])
        # Welche alten Zeilen weichen? Kurze Bruchstücke (unter FORMEL_ZEILE_BLEIBT Zeichen) immer – auch Zähler und Nenner
        # eines Bruchs oder die Einträge eines Vektors liest das Programm als eigene Zeilen –, längere, wenn ihr Inhalt
        # klar in der Formel steckt (FORMEL_DECKUNG) oder sie zu den ihr ähnlichsten gehören (so viele, wie die Formel
        # Zeilen hat, mindestens FORMEL_DECKUNG_MIN). Die übrigen bleiben: Die Layout-Erkennung fasst Aufgaben a) b) c)
        # manchmal in einem Bereich zusammen, von denen PP-FormulaNet nur eine liest.
        formel = _kompakt(" ".join(zeilen))
        if flach and drin:
            alt = "".join(_kompakt(" ".join(w.text for w, _ in sorted(ws, key=lambda x: x[1].x0))) for _, ws in alt_zeilen)
            if len(alt) >= FORMEL_FLACH_VOLL * len(formel) and \
                    difflib.SequenceMatcher(None, alt, formel, autojunk=False).ratio() >= FORMEL_FLACH_GLEICH:
                continue
        ersetzt, lange, marken = [], [], set()
        formel_lage = _lagezeichen(" ".join(zeilen))
        eigene_marke = bool(zeilen) and _FORMEL_MARKE.match(zeilen[0].strip())
        for _, ws in alt_zeilen:
            ws = sorted(ws, key=lambda x: x[1].x0)
            k = _kompakt(" ".join(w.text for w, _ in ws))   # samt Marke: "a) -2x+1 < -3" ist kein Bruchstück
            if len(ws) > 1 and not eigene_marke and _AUFGABE.match(ws[0][0].text) and \
                    _lagezeichen(ws[0][0].text) not in formel_lage:
                marken.add(id(ws[0][0]))                # bleibt stehen
                ws = ws[1:]
            if len(k) < FORMEL_ZEILE_BLEIBT:
                ersetzt += ws
                continue
            d = sum(m.size for m in difflib.SequenceMatcher(None, k, formel, autojunk=False).get_matching_blocks()) / len(k)
            lange.append((d, ws))
        lange.sort(key=lambda x: -x[0])
        for rang, (d, ws) in enumerate(lange):
            if d >= FORMEL_DECKUNG or (rang < len(zeilen) and d >= FORMEL_DECKUNG_MIN):
                ersetzt += ws
        if drin and not ersetzt:
            continue                                    # nichts davon ist diese Formel: alte Lesung bleibt
        zeilen = _zahlen_vom_zeilenleser(zeilen, [w.text for w, _ in ersetzt])
        # Lage: der Formelbereich der Layout-Erkennung (genauer als die alte Lesung), ohne die Höhe stehen bleibender
        # Zeilen – die Formel liegt zwischen der nächsten bleibenden darüber und der darunter
        flaeche = pymupdf.Rect(rect)
        if ersetzt and len(ersetzt) + len(marken) < len(drin):
            weg_ids = {id(w) for w, _ in ersetzt}
            mitte = sum((bx.y0 + bx.y1) / 2 for _, bx in ersetzt) / len(ersetzt)
            for w, bx in drin:
                if id(w) in weg_ids or id(w) in marken:
                    continue
                if bx.y1 <= mitte:
                    flaeche.y0 = max(flaeche.y0, bx.y1)
                elif bx.y0 >= mitte:
                    flaeche.y1 = min(flaeche.y1, bx.y0)
            if flaeche.height < 0.2 * rect.height:          # (bleibende Zeilen überlappen: dann eben der ganze Bereich)
                flaeche = pymupdf.Rect(rect)
        h = flaeche.height / len(zeilen)
        ziele = [(z, pymupdf.Rect(flaeche.x0, flaeche.y0 + k * h, flaeche.x1, flaeche.y0 + (k + 1) * h), [])
                 for k, z in enumerate(zeilen)]
        if ziele:
            ziele[0] = (ziele[0][0], ziele[0][1], [w for w, _ in ersetzt])
        if not ziele:
            continue
        order = min((w.order for w, _ in drin if w.order is not None), default=None)
        weg = {id(w) for _, _, ws in ziele for w in ws}
        out = [w for w in out if id(w) not in weg]
        alte = [(w, b, zi) for zi, (_, ws) in enumerate(alt_zeilen) for w, b in sorted(ws, key=lambda x: x[1].x0)
                if id(w) in weg]
        lagen = _formel_lagen([z for z, _, _ in ziele], alte)
        breiten = sorted(b.width / len(n) for w, b in drin if (n := _lagezeichen(w.text)))
        cw = FORMEL_ZEICHEN_BREIT * breiten[len(breiten) // 2] if breiten else None
        for j, (z, r, _) in enumerate(ziele):
            worte = z.split()
            for k, (text, b) in enumerate(zip(worte, lagen[j] or _formel_zeile_verteilt(worte, r, cw))):
                if lagen[j]:
                    # höchstens so hoch wie zwei Zeichenbreiten, mittig über den alten Zeichen: Die Textebene setzt die
                    # Schrift so hoch wie das Wort und staucht sie auf seine Breite (GlyphLessFont, ein Zeichen = 0,5 em) –
                    # MuPDF staucht dabei die Höhe mit, ein schmales Wort in der hohen Box einer Handschriftzeile lag dort
                    # an deren Unterkante ("|(5;" 14 von 37 pt hoch)
                    band = min(b.height, 2 * b.width / max(1, len(text)))
                    b = pymupdf.Rect(b.x0, (b.y0 + b.y1 - band) / 2, b.x1, (b.y0 + b.y1 + band) / 2)
                    # nicht über den Formelbereich hinaus: Am Rand um nicht getroffene Zeichen verlängert, ragte "|b⃗|"
                    # links aus der Seite
                    if b.x0 < rect.x0 or b.x1 > rect.x1:
                        breit = min(b.width, rect.width)
                        x0 = min(max(b.x0, rect.x0), rect.x1 - breit)
                        b = pymupdf.Rect(x0, b.y0, x0 + breit, b.y1)
                b = zurueck((b.x0, b.y0, b.x1, b.y1))
                out.append(Word(text, 100 * wert, b[0], b[1], b[2], b[3], rot, FORMEL_VAR, ("F", i, j), None,
                                order + (j, k) if order is not None else None, 1))
    return out, weights


VL_VAR = 34                   # Variante der Wörter, die PaddleOCR-VL gelesen hat (Folienmodus mit Grafikkarte)
# Blöcke dieser Arten ersetzen nie: Tabellen und Text in Bildern liest das Programm besser (Entwicklungssatz: Tabellen
# 947 statt 1244 von 1299 Wörtern, Text in Diagrammen fast nichts; Simulation 2026-12-07)
VL_OHNE = frozenset({"table", "image", "chart", "seal", "header_image", "footer_image"})
VL_WENIGER = 0.2              # ein Block ersetzt, wenn er so viel weniger Unsinn liest (Anteil der Buchstabenwörter) ...
VL_WENIGER_MIN = 2            # ... mindestens so viel weniger ...
VL_GUELTIG_BLEIBT = 0.8       # ... und dabei mindestens so viele gültige Wörter wie das Programm
VL_SEITENREGEL = True         # auf Seiten mit Handschrift (_vl_lesen) genügt für die übrigen Textblöcke _vl_genuegt
VL_SEITE_MIN, VL_SEITE_ANTEIL = 3, 0.10   # Seite aus vielen kurzen Blöcken: so viel weniger Unsinn insgesamt (Wörter, Anteil), ...
VL_SEITE_BEHOBEN = 0.5        # ... und mindestens so viel vom Unsinn ihrer Textblöcke behoben (_vl_seite_ganz)
VL_GEDRUCKT, VL_GEDRUCKT_MIN = 0.6, 3    # ein Block ist gedruckt, wenn Tesseract mindestens diesen Anteil der Wörter von PaddleOCR genauso liest (ab so vielen)
VL_LAUTER_GEDRUCKT = (8, 0.9)            # ... und auf einer Seite mit Handschrift erst ab so vielen Wörtern und diesem Anteil
TABELLE_EINIG, TABELLE_MIN = 0.6, 4        # in einer Tabelle steht Handschrift, wenn Tesseract weniger als diesen Anteil der Wörter und Zahlen von PaddleOCR genauso liest
                                         # (wie VL_GEDRUCKT; mit 0,8 lasen die Modelle auch schlecht gescannte gedruckte Tabellen und verloren Wörter) und mindestens so viele anders ...
TABELLE_FEST = 0.5                       # ... ab diesem Anteil (ein Formular mit gedruckter Beschriftung) bleibt stehen, was beide gleich lesen
TABELLE_GLEICH = 0.85                    # liest das Modell so viel wie das Programm, bleibt es bei dessen Lesung (sie weiß genauer, wo was steht)
VL_EINIG, VL_EINIG_MIN = 0.42, 8  # Handschrift ist auch eine Seite, auf der Tesseract weniger als diesen Anteil der Wörter von PaddleOCR
                              # (mindestens so viele) genauso liest. Das merkt auch Fehler, die gültige Wörter ergeben ("hoben" statt
                              # "haben"). Entwicklungsseiten 2026-12-23: reine Handschrift 0,05 bis 0,39, Druck 0,44 bis 1 (Mitte 0,95).
                              # Mit 0,6 verlor der Regressionssatz 9 von 2935 Treffern; je Block statt je Seite verlor Druck 10 Wörter
VL_FORMEL = frozenset({"display_formula", "inline_formula"})   # Formelblöcke von PaddleOCR-VL (s. _vl_einsetzen)
VL_WIEDER = re.compile(r"(.{2,40}?)\1{3,}", re.S)   # das Modell lief im Kreis (auf einer Bildschirmseite 2000 Wörter)
VL_WIEDER_TABELLE = re.compile(r"(.{2,80}?)\1{7,}", re.S)   # (in Tabellen wiederholen sich Zahlen und leere Zellen auch sonst)
# Formelschreibweise (wie test/pruefstand.formelzeichen): griechische Buchstaben, Hoch-/Tiefzeichen, Wurzel, Summe, Akzent,
# Mal-, Vergleichs- und Pfeilzeichen – solche Wörter sind kein Unsinn, nur kein Wörterbuchwort
_VL_FORMELZEICHEN = re.compile("[Ͱ-Ͽἀ-῿²³¹⁰-₟ᴬ-ᵪᶛ-ᶿ"
                               "√∛∜∑∏∫∬∮∞∂∇±∓×÷·⋅∘≤≥≠≈≡∼≃≅∝→←↔⇒⇐⇔∈∉⊂⊆⊃⊇∪∩′″^_̀-ͯ⃐-⃿]")
_VL_BEZEICHNER = re.compile(r"^[A-Za-z]{1,3}\d+(?:[-/][A-Za-z]{1,3}\d+)*$")   # "P1", "rP1-P2": Bezeichner, kein Unsinn


FORMELN_GPU = True            # liest die Grafikkarte mit (_vl_an), liest sie auch die Formeln (folienmodus.FormelDienstGPU):
                              # dieselben Modelle, ein eigener Prozess statt hinter den Zeilen im Lesedienst des Prozessors
ZEILEN_GPU = True             # ... und liest die Zeilen, die PaddleOCR auf dem Prozessor findet (folienmodus.ZeilenDienstGPU:
                              # ohne TF32 wie der Prozessor, das Lesen ist der teure Teil)


def _vl_an(dienst, vl=None):
    """Liest PaddleOCR-VL mit? Nur im Folienmodus, mit vorhandener Umgebung (Ordner "paddle_gpu", siehe
    grafikkarte_einrichten.cmd) und wenn eingeschaltet: vl=True/False (Schalter "Handschrift mit Grafikkarte", --vl);
    vl=None (Prüfwerkzeuge): Umgebungsvariable PDF_OCR_VL=1."""
    if vl is None:
        vl = os.environ.get("PDF_OCR_VL") == "1"
    return dienst is not None and bool(vl) and (folienmodus.vl_verfuegbar() or folienmodus.hs_ordner() is not None)


def _vl_lesen(dienst, rgb, rahmen, px_per_pt, img_rot, pimg, report, words):
    """Textblöcke der Seite von PaddleOCR-VL -> ([(Zeilen lesbaren Texts, Rechteck, Art)] in Anzeige-Koordinaten (pt,
    gedreht wie das Bild für PaddleOCR), Lage) – ohne die Arten VL_OHNE und ohne Blöcke, in denen das Modell im Kreis
    lief.
    In Schritten: erst nur das Layout der Seite (unter einer Sekunde), dann die Blöcke, die die Lesung des Programms (words:
    fertig, mit PaddleOCR und Formeln) für sich ersetzen könnten (_vl_kann_ersetzen), und nur wenn einer davon ersetzt – also
    auf Seiten mit Handschrift – die übrigen Text- und Formelblöcke. Alles andere verwirft _vl_einsetzen ohnehin; es zu lesen
    kostete nur Zeit, auf dicht bedruckten Seiten über eine Minute je Seite (Entwicklungsseiten aus Moodle, 2026-12-15: nötig
    waren 7 % der erzeugten Zeichen, auf 41 von 55 Seiten kein Block). Das Modell liest jeden Block für sich: Ein Block
    liest sich allein genau wie in der ganzen Seite (geprüft)."""
    ort = "gpu" if folienmodus.vl_verfuegbar() else "cpu"
    report("v", 0.0, T("wartet auf die Grafikkarte") if ort == "gpu" else T("wartet auf das Handschrift-Modell"))
    t0 = time.perf_counter()
    lay = dienst.vl_layout(rgb[rahmen[1]:rahmen[3], rahmen[0]:rahmen[2]] if rahmen else rgb,
                           beginnt=lambda: report("v", 0.0, T("Handschrift suchen"), uhr=True, ort=ort),
                           startet=lambda: report("v", 0.0, T("Handschrift-Modell startet"), ort=ort))
    if not lay:
        ZEITEN.seit("vl", t0)
        return []
    nummer, layout = lay
    ox, oy = (rahmen[0], rahmen[1]) if rahmen else (0, 0)
    w0, h0 = pimg.rgb.shape[1] / pimg.scale, pimg.rgb.shape[0] / pimg.scale       # ungedreht, in pt
    hin = _vl_hin(img_rot, w0, h0)

    def rechteck(box):
        return pymupdf.Rect((box[0] + ox) / px_per_pt, (box[1] + oy) / px_per_pt,
                            (box[2] + ox) / px_per_pt, (box[3] + oy) / px_per_pt)

    def lies(boxen, weiter=False, tabelle=False):
        roh = dienst.vl_lesen(nummer, boxen, weiter=weiter, tabelle=tabelle,
                              beginnt=lambda: report("v", 0.0, T("Handschrift lesen"), uhr=True, ort=ort))
        out = []
        for art, box, t in roh or []:
            if art in VL_OHNE and not tabelle or not tabelle and VL_WIEDER.search("".join(t.split())):
                continue
            zeilen = folienmodus.vl_tabelle(t) if tabelle else folienmodus.vl_zeilen(t)
            if tabelle and VL_WIEDER_TABELLE.search("".join("".join(z.split()) for z in zeilen)):
                continue
            if zeilen:
                out.append((zeilen, rechteck(box), "table" if tabelle else art))
        return out

    def paar(zeilen, r):                               # (Wörter des Programms, Wörter des Modells) in einem Block
        return _vl_alt(words, r, hin), [t for z in zeilen for t in z.split()]
    alt = [(art, box, _vl_alt(words, rechteck(box), hin)) for art, box in layout if art not in VL_OHNE]
    # 1. Sind sich Tesseract und PaddleOCR fast nie einig (VL_EINIG), ist es Handschrift: alle Blöcke lesen. Sonst die Blöcke, die für
    #    sich ersetzen könnten (auch ein Formelblock kann das, s. _vl_einsetzen); ersetzt einer, ist es eine Seite mit Handschrift
    #    Einen Block, in dem sie sich einig sind (VL_GEDRUCKT), liest GLM-OCR nicht: Er ist gedruckt, und sein "Unsinn" sind Namen und Fachwörter. Qwen auf der
    #    Grafikkarte prüft auch solche Blöcke: Das kostet dort kaum Zeit, und es liest Gedrucktes gut
    n, einig, einzeln, zahlen = pimg.einig
    uneinig = n >= VL_EINIG_MIN and einig < VL_EINIG * n
    einzeln, zahlen = ([((b.tl + b.br) / 2, ja) for b, ja in ((hin(b), ja) for b, ja in x)] for x in (einzeln, zahlen))

    def gleiche(box, paare):                           # [genauso gelesen?, …] der Wörter im Block
        r = rechteck(box)
        return [ja for p, ja in paare if r.contains(p)]

    def gedruckt(box, ab=VL_GEDRUCKT_MIN, anteil=VL_GEDRUCKT):
        # hat PaddleOCR die Seite nicht gelesen (folienmodus.lohnt), zählt, welche Wörter das Programm sicher gelesen hat
        g = gleiche(box, einzeln) if n else [w.conf >= 80 and w.support > 1 for w, _ in _vl_im_block(words, rechteck(box), hin) if any(c.isalnum() for c in w.text)]
        return ort == "cpu" and not uneinig and len(g) >= ab and sum(g) >= anteil * len(g)
    gelesen = [box for _, box, a in alt if uneinig or _vl_kann_ersetzen(a) and not gedruckt(box)]
    out = lies(gelesen, weiter=True) if gelesen else []
    handschrift = uneinig or any(_vl_ersetzt(*paar(z, r)) for z, r, _ in out)
    # 2. sonst: Ist der Unsinn über viele kurze Blöcke verteilt (Überschriften, Stichpunkte), die Seite als Ganzes beurteilen
    if VL_SEITENREGEL and not handschrift:
        unsinnig = [(box, a) for art, box, a in alt if art not in VL_FORMEL and _vl_unsinn(_vl_zusammen(a)) and not gedruckt(box)]
        noetig = max(VL_SEITE_MIN, VL_SEITE_ANTEIL * sum(1 for _, _, a in alt for t in _vl_zusammen(a) if _vl_wortartig(t)))
        if sum(_vl_unsinn(_vl_zusammen(a)) for _, a in unsinnig) >= noetig:
            rest = [box for box, _ in unsinnig if box not in gelesen]
            out += lies(rest, weiter=True) if rest else []
            gelesen += rest
            handschrift = _vl_seite_ganz([paar(z, r) for z, r, art in out if art not in VL_FORMEL], noetig)
    # 3. Tabellen, in denen Tesseract und PaddleOCR sich oft uneins sind, sind von Hand ausgefüllt. Sind sie sich in der Hälfte einig, ist es ein Formular mit
    #    gedruckter Beschriftung: Dann bleibt stehen, was beide gleich lesen (seine Mitten gehen mit), nur den Rest liest das Modell (_vl_einsetzen)
    tabellen = [box for art, box in layout if art == "table" and len(g := gleiche(box, zahlen)) - sum(g) >= TABELLE_MIN and sum(g) < TABELLE_EINIG * len(g)]
    for z, r, art in lies(tabellen, True, True) if tabellen else []:
        g = [(p, ja) for p, ja in zahlen if r.contains(p)]
        fest = [p for p, ja in g if ja]
        out.append((z, r, art, fest if len(fest) >= TABELLE_FEST * len(g) else []))
    # 4. auf Seiten mit Handschrift zählen auch die übrigen Textblöcke (_vl_genuegt) und alle Formelblöcke – außer lauter Gedrucktem
    out += lies([box for art, box, _ in alt if handschrift and box not in gelesen and (VL_SEITENREGEL or art in VL_FORMEL) and not gedruckt(box, *VL_LAUTER_GEDRUCKT)])
    ZEITEN.seit("vl", t0)
    return (out, (img_rot, w0, h0), handschrift) if out else []


def _vl_zusammen(ts):
    """Trennungen am Zeilenende zusammenfügen ("Beschleunig-" + "ungsmessung"): Ihre Hälften sind kein Unsinn."""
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


def _vl_wortartig(t):
    """Ein Buchstabenwort (mindestens 3 Buchstaben), nicht in Formelschreibweise"""
    w = t.strip(".,;:()[]{}")
    formel = bool(_VL_FORMELZEICHEN.search(w)) or (bool(w) and all(c in "=+<>-/|" for c in w))
    return sum(c.isalpha() for c in lexicon.core_of(t)) >= 3 and not formel


def _vl_unsinn(ts):
    return sum(1 for t in ts if _vl_wortartig(t) and not lexicon.is_valid(t)
               and not _VL_BEZEICHNER.match(lexicon.core_of(t)))


def _vl_kann_ersetzen(alt):
    """Könnte ein Block von PaddleOCR-VL diese Wörter des Programms (in Lesereihenfolge) ersetzen? _vl_ersetzt verlangt,
    dass das Modell um mindestens max(VL_WENIGER_MIN, VL_WENIGER x Buchstabenwörter) weniger Unsinn liest – so viel Unsinn
    muss die Lesung des Programms also schon enthalten (weniger als keinen kann das Modell nicht lesen). Das steht fest,
    bevor das Modell den Block liest."""
    alt = _vl_zusammen(alt)
    return _vl_unsinn(alt) >= max(VL_WENIGER_MIN, VL_WENIGER * sum(1 for t in alt if _vl_wortartig(t)))


def _vl_hin(img_rot, w0, h0):
    """-> Funktion: Wort -> Box in Anzeige-Koordinaten (gedreht wie das Bild für PaddleOCR-VL)"""
    def hin(w):
        return pymupdf.Rect(_bbox(_rotate_pts([(w.x0, w.y0), (w.x1, w.y1)], img_rot, w0, h0))) if img_rot else \
            pymupdf.Rect(w.x0, w.y0, w.x1, w.y1)
    return hin


def _vl_im_block(ws, rect, hin):
    """[(Wort, Box)] der Wörter, deren Mitte im Block liegt (2 pt Rand)"""
    weit = rect + (-2, -2, 2, 2)
    return [(w, b) for w, b in ((w, hin(w)) for w in ws) if weit.contains((b.tl + b.br) / 2)]


def _vl_alt(words, rect, hin):
    """Die Wörter des Programms in einem Block von PaddleOCR-VL, in Lesereihenfolge"""
    return [w.text for _, ws in _vl_alte_zeilen(_vl_im_block(words, rect, hin))
            for w, _ in sorted(ws, key=lambda x: x[1].x0)]


def _vl_ersetzt(alt, neu):
    """Ersetzt die Lesung von PaddleOCR-VL (Wörter neu) die des Programms im selben Block (Wörter alt, in Lesereihenfolge)?
    Ja, wenn sie deutlich weniger Unsinn enthält – Buchstabenwörter, die kein Wort sind ("Rarhanyy"; Formelschreibweise,
    Bezeichner wie "rP1-P2" und Trennungen am Zeilenende zählen nicht) – und dabei nicht weniger gültige Wörter liest.
    Gedruckten Text liest das Programm fast ohne Unsinn, dort ersetzt das Modell kaum etwas; in Handschrift liest das
    Programm viel Unsinn. Simulation auf den Seiten des Prüfstands (2026-12-07): Entwicklung 5140 -> 5221 Treffer,
    Müll 532 -> 464 (Handschrift 207 -> 288 von 406), Regression unverändert; die frühere Regel "mehr gültige Wörter"
    verlor Formelzeilen ("φ = φ₀ − Δφ" zählt nicht als Wort) und brachte Müll in Fließtext und Bildschirmfotos."""
    alt, neu = _vl_zusammen(alt), _vl_zusammen(neu)
    woerter = sum(1 for t in alt if _vl_wortartig(t))
    gueltig_alt = sum(1 for t in alt if lexicon.is_valid(t))
    gueltig_neu = sum(1 for t in neu if lexicon.is_valid(t))
    return (_vl_unsinn(alt) - _vl_unsinn(neu) >= max(VL_WENIGER_MIN, VL_WENIGER * woerter)
            and gueltig_neu >= VL_GUELTIG_BLEIBT * gueltig_alt)


def _vl_seite_ganz(paare, noetig):
    """Handschrift, obwohl kein Block für sich ersetzt? Eine Seite aus vielen kurzen Blöcken (Überschriften, Stichpunkte) hat je
    Block nur ein, zwei Lesefehler – zu wenig für _vl_ersetzt. Dann zählen ihre Blöcke zusammen: Das Modell muss mindestens die
    Hälfte ihres Unsinns zu gültigen Wörtern machen, insgesamt mindestens noetig Wörter, und darf keine gültigen verlieren.
    paare: [(Wörter des Programms, Wörter des Modells)] der Textblöcke. Simulation 2026-12-23: Heftseiten 533 -> 541 von 611
    Handschriftwörtern, auf den Entwicklungsseiten sonst nichts geändert."""
    paare = [(a, n) for a, n in ((_vl_zusammen(a), _vl_zusammen(n)) for a, n in paare) if _vl_unsinn(a)]
    alt, neu = sum(_vl_unsinn(a) for a, _ in paare), sum(_vl_unsinn(n) for _, n in paare)
    return (alt - neu >= max(noetig, VL_SEITE_BEHOBEN * alt) and
            sum(lexicon.is_valid(t) for _, n in paare for t in n) >= sum(lexicon.is_valid(t) for a, _ in paare for t in a))


def _vl_genuegt(alt, neu):
    """Reicht die Lesung eines Textblocks auf einer Seite, die sicher Handschrift enthält (ein anderer Block ersetzt nach
    _vl_ersetzt)? Dort liest das Modell fast immer besser, auch wo der Unsinn nur gleich bleibt (kurze Zeilen, Überschriften,
    falsch gelesene gültige Wörter): nicht mehr Unsinn und kaum weniger gültige Wörter genügen. Simulation 2026-12-23
    (84 Entwicklungs- und 13 Heftseiten): Handschrift 829 -> 893 von 1017 Wörtern, die übrigen 5102 Wörter unverändert; auf allen
    Seiten angewandt verlor Druck 13 Wörter und gewann 50 falsche."""
    alt, neu = _vl_zusammen(alt), _vl_zusammen(neu)
    return (_vl_unsinn(neu) <= _vl_unsinn(alt)
            and sum(1 for t in neu if lexicon.is_valid(t)) >= VL_GUELTIG_BLEIBT * sum(1 for t in alt if lexicon.is_valid(t)))


def _vl_alte_zeilen(drin):
    """Wörter des Programms in einem Block [(Wort, Box)] -> alte Zeilen [[Mitte, [(Wort, Box), …]], …] (nach der Mitte)"""
    hoehe = sorted(b.height for _, b in drin)[len(drin) // 2] if drin else 0
    zeilen = []
    for w, b in sorted(drin, key=lambda x: (x[1].y0 + x[1].y1) / 2):
        m = (b.y0 + b.y1) / 2
        if zeilen and abs(m - zeilen[-1][0]) <= 0.5 * hoehe:
            zeilen[-1][1].append((w, b))
        else:
            zeilen.append([m, [(w, b)]])
    return zeilen


def _vl_einsetzen(words, weights, vl):
    """Blöcke von PaddleOCR-VL an die Stelle der Wörter setzen, die das Programm dort gelesen hat – wo das Modell deutlich
    weniger Unsinn liest (_vl_ersetzt), also fast nur in Handschrift; Formelblöcke des Modells außerdem auf Seiten, auf
    denen schon ein Block ersetzt wird (Handschrift), wenn sie nicht mehr Unsinn enthalten.
    Handschriftliche Formeln liest das Modell viel besser als PP-FormulaNet, gedruckte schlechter (Formeltest 2026-12-07:
    Heft 35 -> 13 % Zeichenfehler, ein gedrucktes Blatt 6 -> 23 %, wenn alle Formelblöcke ersetzen). Lage der Wörter
    wie bei den Formeln: Zeichen für Zeichen an den alten Wörtern ausgerichtet (_formel_lagen), sonst über die Zeile
    verteilt (die Zeilen teilen sich die Höhe des Blocks)."""
    if not vl or not vl[0]:
        return words, weights
    bloecke, (img_rot, w0, h0), *seite = vl
    shown_w, shown_h = (h0, w0) if img_rot in (90, 270) else (w0, h0)
    hin = _vl_hin(img_rot, w0, h0)                     # Wort -> Box in Anzeige-Koordinaten

    def zurueck(r):
        return _bbox(_to_page([(r[0], r[1]), (r[2], r[3])], img_rot, shown_w, shown_h)) if img_rot else tuple(r)
    rot = (-img_rot) % 360

    def im_block(ws, rect):
        return _vl_im_block(ws, rect, hin)
    plan, tabellen = [], [(i, z, r, a[1]) for i, (z, r, *a) in enumerate(bloecke) if a[:1] == ["table"]]     # erst für alle Blöcke entscheiden, dann einsetzen
    for i, (zeilen, rect, *art) in enumerate(bloecke):
        if art[:1] == ["table"]:
            continue
        alt = _vl_alt(words, rect, hin)                # (wie in _vl_lesen bei der Wahl der Blöcke)
        neu = [t for z in zeilen for t in z.split()]
        plan.append((i, zeilen, rect, art[0] if art else "", alt, neu, _vl_ersetzt(alt, neu)))
    handschrift = any(p[6] for p in plan) or any(seite)   # (seite: Urteil von _vl_lesen über die ganze Seite)
    out = list(words)
    for i, zeilen, rect, art, alt, neu, ja in plan:
        if not ja and not (handschrift and (_vl_unsinn(_vl_zusammen(neu)) <= _vl_unsinn(_vl_zusammen(alt)) if art in VL_FORMEL
                                            else VL_SEITENREGEL and _vl_genuegt(alt, neu))):
            continue
        drin = im_block(out, rect)
        alt_zeilen = _vl_alte_zeilen(drin)
        weg = {id(w) for w, _ in drin}
        order = min((w.order for w, _ in drin if w.order is not None), default=None)
        out = [w for w in out if id(w) not in weg]
        alte = [(w, b, zi) for zi, (_, ws) in enumerate(alt_zeilen) for w, b in sorted(ws, key=lambda x: x[1].x0)]
        lagen = _formel_lagen(zeilen, alte)
        breiten = sorted(b.width / len(n) for w, b in drin if (n := _lagezeichen(w.text)))
        cw = FORMEL_ZEICHEN_BREIT * breiten[len(breiten) // 2] if breiten else None
        h = rect.height / len(zeilen)
        for j, z in enumerate(zeilen):
            worte = z.split()
            band = pymupdf.Rect(rect.x0, rect.y0 + j * h, rect.x1, rect.y0 + (j + 1) * h)
            for k, (text, b) in enumerate(zip(worte, lagen[j] or _formel_zeile_verteilt(worte, band, cw))):
                if lagen[j]:                           # wie in _formeln_einsetzen: flach, nicht über den Block hinaus
                    hb = min(b.height, 2 * b.width / max(1, len(text)))
                    b = pymupdf.Rect(b.x0, (b.y0 + b.y1 - hb) / 2, b.x1, (b.y0 + b.y1 + hb) / 2)
                    if b.x0 < rect.x0 or b.x1 > rect.x1:
                        breit = min(b.width, rect.width)
                        x0 = min(max(b.x0, rect.x0), rect.x1 - breit)
                        b = pymupdf.Rect(x0, b.y0, x0 + breit, b.y1)
                b = zurueck((b.x0, b.y0, b.x1, b.y1))
                out.append(Word(text, 90.0, b[0], b[1], b[2], b[3], rot, VL_VAR, ("V", i, j), None,
                                order + (j, k) if order is not None else None, 1))
    for i, zeilen, rect, einig in tabellen:
        drin = im_block(out, rect)
        fest = {id(w) for w, b in drin if any(b.contains(p) for p in einig)}
        lagen = _tabelle_lagen(zeilen, drin, rect)     # je Wort (Box, altes Wort an dieser Stelle oder None)
        neu = [(j, k, t, b) for j, (z, l) in enumerate(zip(zeilen, lagen)) for k, (t, (b, w)) in enumerate(zip(z.split(), l)) if id(w) not in fest]
        if fest:                                       # was stehen bleibt, nicht noch einmal schreiben, auch wenn das Zuordnen danebenging
            getroffen = {id(w) for l in lagen for _, w in l}
            uebrig = collections.Counter(_tabelle_kern(w.text) for w, _ in drin if id(w) in fest - getroffen)
            neu = [x for x in neu if not uebrig[_tabelle_kern(x[2])] or uebrig.subtract([_tabelle_kern(x[2])])]
        if not _tabelle_ersetzt([w.text for w, _ in drin if id(w) not in fest], [t for _, _, t, _ in neu], bool(fest)):
            continue
        weg = {id(w) for w, _ in drin} - fest
        order = min((w.order for w, _ in drin if w.order is not None), default=None)
        out = [w for w in out if id(w) not in weg]
        for j, k, text, b in neu:
            b = zurueck((b.x0, b.y0, b.x1, b.y1))
            out.append(Word(text, 90.0, b[0], b[1], b[2], b[3], rot, VL_VAR, ("V", i, j), None, order + (j, k) if order is not None else None, 1))
    return out, weights


def _tabelle_kern(t):
    return t.lower().strip(".,;:()[]{}|")


def _tabelle_ersetzt(alt, neu, formular=False):
    """Ersetzt die Lesung des Modells (neu) die Wörter einer Tabelle, in denen Tesseract und PaddleOCR sich uneins sind (alt)? Nein, wenn es dort fast dasselbe
    liest (sie waren gedruckt oder deutlich geschrieben), viel weniger (etwas übersprungen) oder mehr Unsinn. In einem Formular auch nicht, wenn es viel mehr
    liest: Dann ist das Zuordnen zu den Wörtern gescheitert, die stehen bleiben."""
    def kerne(ws):
        return collections.Counter(_tabelle_kern(w) for w in ws if any(c.isalnum() for c in w))         # (0,6 ist nicht 0.6)
    a, n = kerne(alt), kerne(neu)
    gleich = sum((a & n).values())
    return (gleich < TABELLE_GLEICH * sum(a.values()) and sum(n.values()) >= 0.6 * sum(a.values()) and not (formular and sum(n.values()) > 1.5 * sum(a.values()) + 2)
            and _vl_unsinn(_vl_zusammen(neu)) <= _vl_unsinn(_vl_zusammen(alt)))


def _tabelle_lagen(zeilen, drin, rect):
    """Wo die Wörter einer Tabelle stehen: Das Modell sagt es nicht, die alte Lesung schon, denn auch falsch gelesene Wörter stehen an der richtigen Stelle.
    Mal schreibt das Modell je Tabellenzeile eine Zeile, mal je Zelle. Je Zeile: erst die Zeilen der Reihe nach einander zuordnen (die ähnlichsten
    zueinander), dann Wort für Wort (_tabelle_worte); eine Zeile ohne Gegenstück liegt zwischen ihren Nachbarn. Je Zelle: alle Wörter fortlaufend.
    drin: [(altes Wort, Box)] -> je Zeile [(Rect, altes Wort an dieser Stelle oder None) je Wort]"""
    alte = [[(_lagezeichen(w.text), b, z, w) for w, b in sorted(ws, key=lambda x: x[1].x0)] for z, (_, ws) in enumerate(_vl_alte_zeilen(drin))]
    neue = [[(t, j) for t in z.split()] for j, z in enumerate(zeilen)]
    if len(neue) > 1.5 * len(alte):
        lage = iter(_tabelle_worte([w for z in neue for w in z], [w for z in alte for w in z], rect, True))
        return [[next(lage) for _ in z] for z in neue]
    gut = [[difflib.SequenceMatcher(None, _lagezeichen(x), "".join(t[0] for t in y), autojunk=False).ratio() + 0.05 for y in alte] for x in zeilen]
    paar = dict(_beste_folge(gut))
    out = [_tabelle_worte(z, alte[paar[j]], pymupdf.Rect(rect.x0, alte[paar[j]][0][1].y0, rect.x1, alte[paar[j]][0][1].y1), False) if j in paar else None for j, z in enumerate(neue)]
    for j, z in enumerate(neue):
        if out[j] is None:
            vor, nach = next((k for k in range(j - 1, -1, -1) if out[k]), None), next((k for k in range(j + 1, len(neue)) if k in paar), None)
            y0 = max(b.y1 for b, _ in out[vor]) if vor is not None else rect.y0
            y1 = min(b.y0 for b, _ in out[nach]) if nach is not None else rect.y1
            h = max(2.0, (y1 - y0) / ((nach if nach is not None else len(neue)) - j))
            wie = min(((abs(k - j), k) for k in paar if len(out[k]) == len(z)), default=None)          # Spalten wie in der nächsten Zeile mit gleich vielen Wörtern
            spalten = [(b.x0, b.x1) for b, _ in out[wie[1]]] if wie else [(rect.x0 + k * rect.width / len(z), rect.x0 + (k + 0.9) * rect.width / len(z)) for k in range(len(z))]
            out[j] = [(pymupdf.Rect(x0, y0, x1, y0 + 0.9 * h), None) for x0, x1 in spalten]
    return out


def _beste_folge(gut):
    """[(i, j), …]: Zuordnung in fester Reihenfolge mit der größten Summe gut[i][j] (dynamische Programmierung)"""
    n, m = len(gut), len(gut[0]) if gut else 0
    wert = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            wert[i][j] = max(wert[i + 1][j], wert[i][j + 1], gut[i][j] + wert[i + 1][j + 1])
    out, i, j = [], 0, 0
    while i < n and j < m:
        if wert[i][j] == gut[i][j] + wert[i + 1][j + 1]:
            out.append((i, j))
            i, j = i + 1, j + 1
        elif wert[i][j] == wert[i + 1][j]:
            i += 1
        else:
            j += 1
    return out


def _tabelle_worte(neue, alte, rect, je_zelle):
    """Wörter des Modells [(Wort, Zeile)] in Lesereihenfolge auf die alten [(Zeichen, Box, Zeile, Wort)] verteilt: die ähnlichsten zueinander, sonst der Reihe
    nach; Wörter ohne Gegenstück liegen in der Lücke zwischen ihren Nachbarn. je_zelle: Ein Zeilenumbruch des Modells sagt nichts.
    -> [(Rect, altes Wort oder None) je Wort]"""
    n, m = len(neue), len(alte)
    gut = [[max(0.05, difflib.SequenceMatcher(None, k, a[0], autojunk=False).ratio() - 0.2) for a in alte] for k in (_lagezeichen(t) for t, _ in neue)]
    lage = [None] * n                                  # je Wort (Box, alte Zeile, altes Wort)
    for i, j in _beste_folge(gut):
        lage[i] = alte[j][1:]
    breite = sorted(b.width / max(1, len(t)) for t, b, *_ in alte)[m // 2] if alte else rect.width / 60
    i = 0
    while i < n:
        if lage[i] is not None:
            i += 1
            continue
        j = i
        while j < n and lage[j] is None:
            j += 1
        vor, nach = lage[i - 1] if i else None, lage[j] if j < n else None
        worte = [t for t, _ in neue[i:j]]
        noetig = sum(len(t) + 1 for t in worte) * breite
        if vor and nach and vor[1] == nach[1]:         # dieselbe Zeile: dazwischen
            stelle = [(vor[0].x1, nach[0].x0, vor[0], len(worte))]
        elif vor and (je_zelle or neue[i][1] == neue[i - 1][1] and neue[j - 1][1] == neue[i][1]) and (rect.x1 - vor[0].x1 > 0.4 * noetig or not nach):
            stelle = [(vor[0].x1, rect.x1, vor[0], len(worte))]
        elif nach and (je_zelle or neue[i][1] == neue[j][1]):
            stelle = [(rect.x0, nach[0].x0, nach[0], len(worte))]
        else:                                          # eigene Zeilen zwischen den Nachbarn
            nr = sorted({z for _, z in neue[i:j]})
            y0, y1 = vor[0].y1 if vor else rect.y0, nach[0].y0 if nach else rect.y1
            h = max(2.0, (y1 - y0) / len(nr))
            stelle = [(rect.x0, rect.x1, pymupdf.Rect(rect.x0, y0 + k * h, rect.x1, y0 + (k + 0.9) * h), sum(z == x for _, z in neue[i:j])) for k, x in enumerate(nr)]
        k = i
        for x0, x1, hoehe, anzahl in stelle:
            zeichen = [len(t) + 1 for t, _ in neue[k:k + anzahl]]
            x1 = max(x0 + 1, min(x1, x0 + 1.5 * sum(zeichen) * breite) if len(stelle) == 1 else x1)
            for c in zeichen:
                w = (x1 - x0) * c / sum(zeichen)
                lage[k] = (pymupdf.Rect(x0, hoehe.y0, x0 + 0.95 * w, hoehe.y1), None, None)
                x0, k = x0 + w, k + 1
        i = j
    return [(b, w) for b, _, w in lage]


def _einigkeit(paddle, tess):
    """(Buchstabenwörter von PaddleOCR ab drei Buchstaben, davon von Tesseract an derselben Stelle genauso gelesen, [(Box, genauso?), …], dasselbe für alle
    Wörter und Zahlen); Groß- und Kleinschreibung und Satzzeichen zählen nicht"""
    def vergleiche(kern, ab):
        zeilen, einzeln = collections.defaultdict(list), []
        for w in tess:
            if k := kern(w.text):
                y = (w.rect.y0 + w.rect.y1) / 2
                zeilen[int(y // 20)].append((k, (w.rect.x0 + w.rect.x1) / 2, y))
        for w in paddle:
            k, r = kern(w.text), w.rect
            if len(k) >= ab:
                z = int((r.y0 + r.y1) / 2 // 20)
                einzeln.append((r, any(k == a and r.x0 - 3 <= x <= r.x1 + 3 and r.y0 - 3 <= y <= r.y1 + 3 for i in (z - 1, z, z + 1) for a, x, y in zeilen[i])))
        return einzeln
    einzeln = vergleiche(lambda t: "".join(c for c in t.lower().replace("ſ", "s") if c.isalpha()), 3)
    return len(einzeln), sum(g for _, g in einzeln), einzeln, vergleiche(lambda t: "".join(c for c in t.lower() if c.isalnum()), 1)


def _fraktur_ohne_paddle(bereiche, paddle, words):
    """Die Fraktur-Bereiche einer Seite, in denen PaddleOCR nicht mitliest. Von der Schrifterkennung gemeldete Fraktur:
    immer. Ein Bild, das nur versuchsweise mit dem Fraktur-Modell gelesen wurde, weil es schlecht gelesen war (_Versuch):
    nur, wenn PaddleOCR dort nicht deutlich mehr gültigen Text liest als das Programm mit dem Fraktur-Modell
    (FRAKTUR_VERSUCH_VORTEIL). Schlecht gelesen ist
    auch ein unscharfes Formular oder Handschrift – dort schnitt das Fraktur-Modell etwas besser ab als deu, PaddleOCR
    aber weit besser als beide, und wurde trotzdem verworfen (Folie mit ausgefülltem Tagesplan: 62 statt 129 von 148
    Wörtern). Echte Fraktur liest PaddleOCR schlechter als das Fraktur-Modell; dort bleibt es draußen."""
    out = []
    for r in bereiche or []:
        if isinstance(r, _Versuch):
            reg = pymupdf.Rect(r)
            p = folienmodus.gueltige_zeichen([w for w in paddle if reg.contains((w.rect.tl + w.rect.br) / 2)])
            t = folienmodus.gueltige_zeichen([w for w in words
                                              if reg.contains(pymupdf.Point((w.x0 + w.x1) / 2, (w.y0 + w.y1) / 2))])
            if p > FRAKTUR_VERSUCH_VORTEIL * t:
                continue
        out.append(r)
    return out


def _paddle_entzerrt(paddle, rgb, bilder, px_per_pt, dienst):
    """Gestreckte Bilder (Bildpunkte auf der Seite nicht quadratisch) liest PaddleOCR zusätzlich entzerrt, die Lesung mit
    mehr gültigem Text gilt – wie im Programm selbst (_bereiche_nachlesen; Organigramm, 1,26-fach gestreckt: 173 -> 183
    von 197 Wörtern). Bilder, die fast die ganze Seite füllen, bleiben: Das sind Scans, oft Faxe mit von Natur aus
    rechteckigen Bildpunkten, die richtig erscheinen. -> Lesungen, im Bild gegebenenfalls ersetzt"""
    for rect, k in bilder:
        x0, y0, x1, y1 = (int(v * px_per_pt) for v in rect)
        crop = rgb[y0:y1, x0:x1]
        if max(k, 1 / k) <= STRECKUNG or crop.size == 0 or crop.size >= 0.9 * rgb.size:
            continue
        size = (crop.shape[1], max(1, round(crop.shape[0] / k)))
        t0 = time.perf_counter()
        lines = dienst.lies(cv2.resize(crop, size, interpolation=cv2.INTER_AREA if k > 1 else cv2.INTER_CUBIC))
        ZEITEN.seit("p", t0)
        if lines is None:
            continue
        neu = folienmodus.paddle_woerter(lines, px_per_pt)
        fy = crop.shape[0] / size[1]                   # zurück in die gestreckte Lage auf der Seite
        ox, oy = x0 / px_per_pt, y0 / px_per_pt
        for p in neu:
            r = p.rect
            p.rect = pymupdf.Rect(ox + r.x0, oy + r.y0 * fy, ox + r.x1, oy + r.y1 * fy)
            if p.zeile:
                p.zeile = (ox + p.zeile[0], oy + p.zeile[1] * fy, ox + p.zeile[2], oy + p.zeile[3] * fy)
        bereich = pymupdf.Rect(rect)
        alt = [p for p in paddle if bereich.contains((p.rect.tl + p.rect.br) / 2)]
        if folienmodus.gueltige_zeichen(neu) > folienmodus.gueltige_zeichen(alt):
            paddle = [p for p in paddle if not bereich.contains((p.rect.tl + p.rect.br) / 2)] + neu
    return paddle


def _affine_box(b, m, scale_in, scale_out):
    """Rechteck (pt) mit einer affinen Abbildung zwischen zwei Pixelrastern umrechnen -> umschließendes
    Rechteck (pt). scale_in/scale_out: Pixel pro pt vor bzw. nach der Abbildung."""
    pts = np.array([[b[0], b[1]], [b[2], b[1]], [b[0], b[3]], [b[2], b[3]]], np.float64) * scale_in
    q = (pts @ m[:, :2].T + m[:, 2]) / scale_out
    return q[:, 0].min(), q[:, 1].min(), q[:, 0].max(), q[:, 1].max()


def estimate_skew(gray, scale, max_angle=6.0):
    """Schräglage der Textzeilen in Grad (Drehung gegen den Uhrzeigersinn, die sie gerade richtet); 0, wenn
    keine eindeutige Lage erkennbar ist. Gesucht wird der Winkel, bei dem die Zeilenprojektion am
    schärfsten ist (Zeilen und Zeilenzwischenräume wechseln am deutlichsten)."""
    f = min(1.0, 1.5 / scale)                          # ~108 dpi genügen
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
    # nur bei deutlich schärferen Zeilen als ohne Drehung (Diagramme, Fotos: keine eindeutige Lage)
    return best if sharpness(best) > 1.15 * sharpness(0.0) else 0.0


def _ocr_upright(gray, scale, mask, pool, threads, fast=False, report=None, bilder=None, fraktur_out=None,
                 fraktur_modus="auto", kurz=False):
    """bilder, fraktur_out: siehe _bereiche_nachlesen. fraktur_modus: "auto" – Fraktur-Nachlese, wenn die
    Schrifterkennung (OSD) auf einer verdächtigen Seite Fraktur meldet; "immer" – auf jeder Seite (die bessere
    Lesung gilt, für Fraktur, die die Erkennung übersieht); "aus" – nie. kurz: verkürzte Lesung (siehe STAGE1)."""
    pimg = PageImage(None, scale, mask)
    report = report or (lambda *a, **k: None)

    # Stufe 1 -----------------------------------------------------------------------------
    weights = {v: x[3] for v, x in enumerate(STAGE1 + ([EXTRA_VARIANT] if EXTRA_VARIANT else []))}
    t0, tz = time.monotonic(), time.perf_counter()
    stage1, words1 = run_stage1(gray, pimg.scale, pool, threads, 0, weights, fast, t0 + STAGE1_DEADLINE, report, kurz)
    t_stage1 = time.monotonic() - t0
    tz = ZEITEN.seit("s1", tz)
    # Liegt die Seite quer oder kopfüber? Nur bei verdächtigem Ergebnis die Ausrichtung prüfen
    # (Tesseract-OSD) und Stufe 1 auf dem gedrehten Bild wiederholen.
    deadline = time.monotonic() + STAGE2_PAGE_DEADLINE   # gemeinsame Frist aller Zusatzlesungen der Seite
    fraktur = turned = False                            # Fraktur-Seite? (meldet dieselbe OSD wie die Ausrichtung)
    gemeldet = False                                    # hat die OSD selbst Fraktur gemeldet?
    if suspicious(words1):
        report("s1", 0.0, T("Ausrichtung prüfen"))
        turn, script, script_conf = detect_orientation(gray, pimg.scale, threads, deadline)
        tz = ZEITEN.seit("osd", tz)
        gemeldet = script == "Fraktur" and script_conf >= FRAKTUR_KONFIDENZ
        fraktur = bool(FRAKTUR_LANG) and gemeldet
        if turn:
            report("s1", 0.0, T("Seite um {grad}° gedreht neu lesen", grad=turn))
            # Die Wiederholung braucht etwa so lange wie die erste Lesung: Frist der Seite, bei großen Seiten
            # (Pläne) aber mindestens das Doppelte der ersten Lesung. Läuft sie ab, bleibt die erste Lesung.
            now = time.monotonic()
            rot_deadline = min(max(deadline, now + 2 * t_stage1 + ROTATION_RETRY_MIN), now + STAGE1_DEADLINE)
            try:
                stage1_rot, words1_rot = run_stage1(gray, pimg.scale, pool, threads, turn, weights, fast,
                                                    rot_deadline, kurz=kurz)
                if quality(words1_rot) > quality(words1):
                    stage1, words1 = stage1_rot, words1_rot
                    turned = True
            except OcrOutOfMemory:
                raise                                  # Speichermangel: ganze Seite mit halber Auflösung
            except OcrError:
                pass                                   # Frist abgelaufen o.ä.: erste Lesung bleibt
            tz = ZEITEN.seit("s1", tz)
    if fraktur_modus != "auto":                        # Einstellung: jede Seite prüfen oder nie
        fraktur = fraktur_modus == "immer" and bool(FRAKTUR_LANG)
    fraktur = fraktur and not turned                   # Fraktur-Nachlese nur auf aufrecht gelesenen Seiten

    # Stufe 2: unsicheres/übersehenes in weiteren Varianten -------------------------------
    report("s2", 0.0, T("Nachlese vorbereiten"))
    dpi = _cap(MAIN_DPI, gray.shape, pimg.scale)
    f = dpi / 72 / pimg.scale
    base = resize_to(gray, f)
    s = pimg.scale * f
    masked = base.copy()
    # sicher Erkanntes abdecken; quer gelesene Wörter nur, wenn sie gültig sind (zwei Varianten können
    # senkrechte Schrift gleich falsch herum lesen), kurze ungültige Lesungen ("MN" für eine Matrix-Ziffer
    # neben der Klammer) ebenfalls nicht – die Nachlese soll sie noch einmal lesen
    def settled(w):
        valid = lexicon.is_valid(w.text)
        if w.conf >= CONFIDENT and valid:
            return True
        return (w.support >= 2 and w.conf >= 60 and (w.rot == 0 or valid)
                and (valid or len(lexicon.core_of(w.text)) >= 4))
    whiten(masked, [(w.x0, w.y0, w.x1, w.y1) for w in words1 if settled(w)], s, pad=0.5)
    stage2 = []
    if not fast and has_ink(masked):          # Schnell-Modus: keine Nachlese
        norm = normalize_background(masked)
        small_f = 0.35
        jobs = []
        # ganze Seite, verstreuter Text (psm 11): schwacher Kontrast/farbig (10) und sehr große Schrift (13)
        rauschen = _nur_rauschen(norm)
        if "norm" in STAGE2 and not rauschen and not kurz:
            jobs.append(pool.submit(ocr_words_until, deadline, norm, s, 0, 10, 11, (), threads))
        if "small" in STAGE2 and not rauschen:
            jobs.append(pool.submit(ocr_words_until, deadline, resize_to(norm, small_f), s * small_f, 0, 13, 11, (),
                                    threads))
        # Ausschnitte (psm 6), gesammelt in wenigen Tesseract-Aufrufen: (Bild, Drehung, Variante, Versatz)
        crops = []
        karte = ink_map(masked, s)
        if "vertical" in STAGE2:
            for x0, y0, x1, y1 in vertical_regions(masked, s, karte=karte):   # senkrechte Schrift, beide Richtungen
                crop = norm[y0:y1, x0:x1]
                crops.append((cv2.rotate(crop, cv2.ROTATE_90_COUNTERCLOCKWISE), 90, 11, (x0, y0)))
                crops.append((cv2.rotate(crop, cv2.ROTATE_90_CLOCKWISE), 270, 12, (x0, y0)))
        if "dark" in STAGE2:
            for x0, y0, x1, y1 in dark_regions(masked, s):               # helle Schrift auf dunkler Fläche
                crop = cv2.normalize(255 - masked[y0:y1, x0:x1], None, 0, 255, cv2.NORM_MINMAX)
                crops.append((crop, 0, 20, (x0, y0)))
        if "ink" in STAGE2:
            for x0, y0, x1, y1 in ink_regions(masked, s, karte=karte):   # übersehene Blöcke einzeln lesen
                crops.append((masked[y0:y1, x0:x1], 0, 21, (x0, y0)))
        # Kurze quer gelesene Wörter (eine Matrix-Spalte "1 2 0 0 2" fasst Tesseract gern zu einer senkrechten
        # "Zeile" zusammen und liest "MN", "©") einzeln aufrecht nachlesen
        H, W = base.shape[:2]
        upright_page = (sum(len(w.text) for w in words1 if w.rot == 0)
                        > 2 * sum(len(w.text) for w in words1 if w.rot != 0))
        for w in words1 if upright_page else []:          # (nicht auf quer liegenden Seiten)
            if w.rot in (90, 270) and len(lexicon.core_of(w.text)) <= 3:
                m = 0.4 * max(w.x1 - w.x0, w.y1 - w.y0)
                x0, y0 = max(0, int((w.x0 - m) * s)), max(0, int((w.y0 - m) * s))
                x1, y1 = min(W, int((w.x1 + m) * s)), min(H, int((w.y1 + m) * s))
                if x1 - x0 > 4 and y1 - y0 > 4:
                    crops.append((base[y0:y1, x0:x1], 0, 22, (x0, y0)))
        # Gruppen (reihum verteilt), je CROP_BATCH Ausschnitte in einem Aufruf – die Wörter kommen in derselben
        # Reihenfolge wie bei einem Aufruf je Gruppe (die Abstimmung entscheidet Gleichstände nach der Reihenfolge)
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
            report("s2", 0.85 * k / len(jobs), T("Nachlese: {k} von {n} Aufträgen fertig", k=k, n=len(jobs)))
        numbers = [w for w in words1 + raw2 if w.rot == 0 and _SHORT_NUMBER.fullmatch(w.text)]
        stage2 = [w for w in raw2 if good_extra_word(w) or _number_in_row(w, numbers)]
    words = vote(stage1 + dedupe(stage2), weights) if stage2 else words1
    tz = ZEITEN.seit("s2", tz)
    report("s2", 0.9, T("Zahlen und Wortabstände prüfen"))
    words = split_spaced(words, gray, pimg.scale, pool, threads, deadline)
    page_h, page_w = (d / pimg.scale for d in gray.shape[:2])
    words = postprocess(plausible(words, page_w, page_h, pimg.mask, gray, pimg.scale))
    tz = ZEITEN.seit("nach", tz)
    words = _bereiche_nachlesen(words, gray, pimg.scale, pimg.mask, bilder, fraktur, threads, report, fraktur_out,
                                mischen=fraktur and not gemeldet,
                                pruefen=fraktur_modus == "auto" and not (turned or fast), deadline=deadline)
    ZEITEN.seit("bereiche", tz)
    weights[FRAKTUR_VAR] = weights[ENTZERRT_VAR] = 1.0
    return words, weights


_HISTORISCH = str.maketrans({"ſ": "s", "ꝛ": "r", "⸗": "-"})
_UMLAUT = {"a": "ä", "o": "ö", "u": "ü", "A": "Ä", "O": "Ö", "U": "Ü"}


def modern(text):
    """Historische Zeichen der Fraktur-Modelle in heutige (für Suche und Kopieren): ſ -> s, ꝛ -> r, ⸗ -> -,
    a/o/u mit übergesetztem e (aͤ) -> ä/ö/ü."""
    text = re.sub("([aouAOU])ͤ", lambda m: _UMLAUT[m.group(1)], text.translate(_HISTORISCH))
    return text.replace("ͤ", "")


def _bereich_lesen(gray, scale, rect, k, lang, var, threads, deadline=None):
    """Ausschnitt rect (pt) in Erkennungsauflösung lesen (psm 3); k != 1: dabei senkrecht um 1/k entzerrt
    (k = Höhe/Breite eines Bildpunkts auf der Seite). deadline: Frist der Seite. -> Wörter in Seitenkoordinaten."""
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
    for w in ws:                       # senkrecht zurück in die gestreckte Lage auf der Seite
        w.x0, w.y0, w.x1, w.y1 = ox + w.x0, oy + w.y0 * k, ox + w.x1, oy + w.y1 * k
        if w.lbox:
            w.lbox = (ox + w.lbox[0], oy + w.lbox[1] * k, ox + w.lbox[2], oy + w.lbox[3] * k)
    return ws


def _bereiche_nachlesen(words, gray, scale, mask, bilder, fraktur, threads, report, fraktur_out=None, mischen=False,
                        pruefen=False, deadline=None):
    """Bereiche gezielt neu lesen und je Bereich die Lesung mit mehr sicher erkanntem, gültigem Text behalten
    (quality; bei Gleichstand bleibt die bisherige):
    - gestreckte Bilder (Bildpunkte auf der Seite nicht quadratisch, z.B. ein in eine Folie verzerrt eingefügter
      Buchscan) zusätzlich entzerrt – Tesseract liest verzerrte Buchstaben schlecht. Bilder mit von Natur aus
      rechteckigen Bildpunkten (Fax) erscheinen auf der Seite richtig; dort gewinnt die bisherige Lesung.
    - auf Fraktur-Seiten (fraktur) jedes große Bild, ohne große Bilder die ganze Seite, mit dem Fraktur-Modell.
    bilder: [(Rechteck in pt, Streckung)] der großen Bilder (PageImage.bilder) oder None, wenn die Seite gedreht oder
    geradegestellt gelesen wurde (dann nur die Fraktur-Nachlese der ganzen Seite). fraktur_out: Liste, an die die
    mit dem Fraktur-Modell übernommenen Bereiche angehängt werden. mischen: zusätzlich Fraktur-Modell und deu
    zusammen probieren – für Seiten, die die Schrifterkennung nicht als Fraktur gemeldet hat (Einstellung "immer"):
    dort ist gebrochene Schrift meist mit Antiqua oder Schreibmaschine gemischt (Urkunde von 1938: 63 % mit dem
    Fraktur-Modell allein, 72 % zusammen). Auf gemeldeter Fraktur bleibt das Modell allein (zusammen wählte die
    Bewertung dort öfter die schlechtere Lesung: Entwicklungsfolie 92,6 % -> 90,4 %).
    pruefen: auch auf nicht gemeldeten Seiten schlecht gelesene Bilder so versuchen (schlecht_gelesen) – die Erkennung
    der Schrift übersieht gebrochene Schrift in Bildern oft, und die bessere Lesung gilt ohnehin.
    deadline: Frist der Zusatzlesungen dieser Seite; danach bleibt die bisherige Lesung."""
    lang_f = FRAKTUR_LANG if fraktur else None
    page_w, page_h = gray.shape[1] / scale, gray.shape[0] / scale

    def inside(w, r):
        cx, cy = (w.x0 + w.x1) / 2, (w.y0 + w.y1) / 2
        return r[0] <= cx <= r[2] and r[1] <= cy <= r[3]

    def schlecht_gelesen(r):
        ws = [w for w in words if inside(w, r)]
        zeichen = sum(len(w.text) for w in ws)
        return zeichen >= FRAKTUR_PRUEF_ZEICHEN and quality(ws) < FRAKTUR_PRUEF_ANTEIL * zeichen
    pruefen = pruefen and bool(FRAKTUR_LANG) and not lang_f
    fremd = {tuple(r) for r, _ in (bilder or []) if pruefen and schlecht_gelesen(r)}   # Bilder für diesen Versuch
    regions = [(r, k) for r, k in (bilder or []) if lang_f or max(k, 1 / k) > STRECKUNG or tuple(r) in fremd]
    # ganze Seite: ohne bekannte Bilder (gedreht gelesen) oder wenn die OSD selbst Fraktur gemeldet hat – nicht bei
    # der Einstellung "immer" auf Seiten ohne große Bilder (dort steht nur echter Text, ein Lesen kostet nur Zeit)
    if lang_f and not bilder and (bilder is None or not mischen):
        regions = [((0, 0, page_w, page_h), 1.0)]
    for rect, k in regions:
        stretched = max(k, 1 / k) > STRECKUNG
        kf = k if stretched else 1.0
        lang_r = FRAKTUR_LANG if tuple(rect) in fremd else lang_f
        tries = (([(LANG, k, ENTZERRT_VAR)] if stretched else []) + ([(lang_r, kf, FRAKTUR_VAR)] if lang_r else [])
                 + ([(f"{lang_r}+{LANG}", kf, FRAKTUR_VAR)] if lang_r and (mischen or tuple(rect) in fremd) else []))
        best, best_q, best_var = None, quality([w for w in words if inside(w, rect)]), None
        for lang, kk, var in tries:
            report("s2", 0.92, T("Fraktur lesen" if var == FRAKTUR_VAR else "verzerrtes Bild entzerrt lesen"))
            try:
                ws = _bereich_lesen(gray, scale, rect, kk, lang, var, threads, deadline)
            except OcrOutOfMemory:
                raise
            except OcrError:
                continue
            ws = plausible(ws, page_w, page_h, mask, gray, scale)
            if var == FRAKTUR_VAR:     # die Nachbearbeitung ist auf Lesefehler von deu abgestimmt – auf der
                for w in ws:           # Fraktur-Lesung kostet sie Wörter (Entwicklungssatz: 89,8 % -> 87,3 %)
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
                fraktur_out.append(_Versuch(rect) if tuple(rect) in fremd else tuple(rect))
    return words


class _Versuch(tuple):
    """Rechteck eines Bildes, das nur versuchsweise mit dem Fraktur-Modell gelesen wurde (schlecht gelesen, von der
    Schrifterkennung nicht als Fraktur gemeldet) und dabei besser abschnitt. Ob dort wirklich Fraktur steht, ist damit
    nicht gesagt – siehe _fraktur_ohne_paddle."""


def _dark_background(crop):
    """Helle Schrift auf dunklem Grund? Entscheidet der Rand des Ausschnitts (dort ist fast nur Grund)."""
    border = np.concatenate([crop[0], crop[-1], crop[:, 0], crop[:, -1]])
    return float(np.median(border)) < (int(crop.min()) + int(crop.max())) / 2


def _ink_groups(gray, scale, w):
    """Zeichengruppen eines waagerechten Worts aus dem Bild: [(x0, x1 in pt, mit Minus?)], Schrifthöhe in pt.
    Zeichen, die enger als eine halbe Schrifthöhe beieinander stehen, bilden eine Gruppe. Ein Minuszeichen
    (flach, auf halber Ziffernhöhe) gehört zur folgenden Zahl ("0 −1 −2" in einer Matrix: drei Gruppen)."""
    x0, y0 = max(0, int(w.x0 * scale)), max(0, int(w.y0 * scale))
    crop = gray[y0:int(w.y1 * scale) + 1, x0:int(w.x1 * scale) + 1]
    if crop.size == 0 or crop.shape[0] < 4 or int(crop.max()) - int(crop.min()) < 60:
        return [], 0
    mid = (int(crop.min()) + int(crop.max())) // 2
    # Schrift = die Pixel, die sich vom Grund abheben: dunkle auf hellem, helle auf dunklem Grund (dunkle Folien)
    ink = (crop > mid if _dark_background(crop) else crop < mid).astype(np.uint8)
    if ink.mean() > 0.5:
        return [], 0                                   # kein klarer Grund (z.B. Bildausschnitt)
    n, lab, st, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    if n < 3:
        return [], 0
    # Teile eines Zeichens, die übereinander liegen (i-Punkt; Ziffern, die an dünnen Verbindungen zerfallen,
    # z.B. die "5" in LaTeX-Schrift), zählen als ein Zeichen – sonst halbiert sich die geschätzte Schrifthöhe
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
            minus = (x, x + cw)                        # Minus-/Bindestrich: gehört zum folgenden Zeichen
            continue
        if not 0.25 * h <= ch <= 1.8 * h:
            continue
        start, signed = x, False
        if minus and 0 <= x - minus[1] <= 0.6 * h:
            start, signed = minus[0], True
        minus = None
        # ein Bindestrich dicht hinter einer Zahl ("10-12") verbindet, ein Minus mit Abstand beginnt eine Zahl
        if runs and start - runs[-1][1] < (0.2 * h if signed else 0.5 * h):
            runs[-1][1] = max(runs[-1][1], x + cw)
        else:
            runs.append([start, x + cw, signed])
    # Lücken, in denen kleine Zeichen stehen (Punkt, Komma: "10.12.2025"), verbinden die Gruppen
    cols = ink.any(axis=0)
    merged = []
    for r in runs:
        if merged and not r[2] and cols[merged[-1][1]:r[0]].any():
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    return [((x0 + a) / scale, (x0 + b) / scale, s) for a, b, s in merged], h / scale


_JUNK_PIECE = set("[](){}|„“”‚‘’'\",.;:")
_NUMERIC_ROW = re.compile(r"[\d\-–—−_+.,\[\](){}|„“”‚‘’'\"!:;]+")  # Zahlen-/Matrixzeile (ohne Buchstaben)


def split_spaced(words, gray, scale, pool, threads, deadline=None):
    """Trennt Zahlen-"Wörter", deren Ziffern weit auseinander stehen – Tesseract liest eine Matrix- oder
    Tabellenzeile "0 0 0 0 0" gern als ein Wort "00000]". Passt die Zeichenzahl zu den Zeichengruppen im Bild
    und ist die Lesung sicher, wird Zeichen für Zeichen getrennt, sonst wird jede Gruppe einzeln nachgelesen.
    Klammern und Anführungszeichen fallen dabei weg."""
    out, reread = [], []
    for w in words:
        numeric = _NUMERIC_ROW.fullmatch(w.text) and sum(c.isdigit() for c in w.text) >= 2
        groups, h = _ink_groups(gray, scale, w) if w.rot == 0 and numeric else ([], 0)
        text = next((t for t in (w.text, w.text.strip(lexicon.EDGE_PUNCT), w.text.strip("[](){}|"))
                     if len(t) == len(groups)), None)
        if text:                    # Klammer/Satzzeichen am Rand zählt bei den Lücken nicht mit
            core = [g for c, g in zip(text, groups) if c not in _JUNK_PIECE]
        else:                       # schmale Reste am Rand (Klammer, Komma) ebenso
            core = [g for g in groups]
            while core and core[-1][1] - core[-1][0] < 0.3 * h:
                core.pop()
            while core and core[0][1] - core[0][0] < 0.3 * h:
                core.pop(0)
            groups = core
        # getrennt wird nur, wo die Lücken so groß sind wie eine Ziffer (vor einem Minus genügt weniger –
        # in Formeln steht es mit kleinem Abstand vor der Zahl)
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
        else:                       # (unsichere Lesung: die Teile einzeln lesen statt ihre Unsicherheit erben)
            reread.append((w, core))
    if reread:                                         # Gruppen einzeln nachlesen (gebündelt)
        f = MAIN_DPI / 72 / scale
        imgs, owners = [], []
        for n, (w, groups) in enumerate(reread):
            pad = 0.2 * (w.y1 - w.y0)
            for k, (gx0, gx1, _) in enumerate(groups):
                x0, y0 = max(0, int((gx0 - pad) * scale)), max(0, int((w.y0 - pad) * scale))
                crop = gray[y0:int((w.y1 + pad) * scale) + 1, x0:int((gx1 + pad) * scale) + 1]
                if crop.size:
                    if crop.shape[0] > 1 and crop.shape[1] > 1 and _dark_background(crop):
                        crop = 255 - crop                      # helle Schrift: für Tesseract umkehren
                    imgs.append(resize_to(crop, f))     # (ohne weißen Rand: eine einzelne "1" läse psm 7 dann als ")")
                    owners.append((n, k, gx0, gx1))
        try:
            results = read_batch(imgs, MAIN_DPI, 7, threads, STAGE2_TIMEOUT, deadline)
        except OcrError:                               # z.B. Tesseract-Fehler: nichts nachgelesen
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
        # Scheitert die Nachlese (Zeitlimit) oder liefert sie gar nichts, bleibt die ursprüngliche Lesung
        # stehen – eine fehlgeschlagene Zusatzlesung darf kein erkanntes Wort ersatzlos entfernen.
        for n, (w, groups) in enumerate(reread):
            out.extend(pieces[n] if pieces[n] and n not in failed else [w])
    return out


def _extractable(code):
    """Liefert das Zeichen echten Text? Fehlt in der PDF die Zuordnung Glyphe -> Unicode, kommt beim Auslesen
    nur Ersatz heraus (U+FFFD, Steuerzeichen, private Codes) – solcher Text muss per OCR gelesen werden."""
    return code >= 0x20 and code != 0xFFFD and not 0xE000 <= code <= 0xF8FF


def _render_dpi(page):
    """Rasterauflösung der Seite: Scans in ihrer nativen Auflösung (100–600 dpi; das spätere Hochskalieren
    mit OpenCV liefert bessere OCR als direktes Rendern), sonst MAIN_DPI; Großformate begrenzt."""
    area = page.rect.width * page.rect.height
    native = None
    for info in page.get_image_info():
        r = pymupdf.Rect(info["bbox"]) & page.rect
        if r.is_empty or r.get_area() < 0.5 * area:
            continue
        dpi = 72 * ((info["width"] * info["height"]) / (r.width * r.height)) ** 0.5
        native = max(native or 0, dpi)
    dpi = min(max(native, 100), 600) if native else MAIN_DPI
    area = page.rect.width * page.rect.height / 72 ** 2                # Fläche in Quadratzoll
    return min(dpi, (RENDER_MPIXELS * 1e6 / max(area, 1e-6)) ** 0.5)  # Speicher bei A0-Plänen begrenzen


def render_page(page, dpi=None):
    """Rendert die (auf Drehung 0 gesetzte) Seite in der Auflösung von _render_dpi (oder dpi)."""
    zoom = (dpi or _render_dpi(page)) / 72
    matrix = pymupdf.Matrix(zoom, zoom)
    pix = page.get_pixmap(matrix=matrix, colorspace=pymupdf.csRGB, alpha=False)
    rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3).copy()
    scale = pix.width / page.rect.width
    # Sichtbarer echter Text wird vor dem Lesen abgedeckt: nur Zeichen, die etwas zeigen (keine Leerzeichen!).
    # Ausnahme: einzelne Zeichen unter einem später gezeichneten Bild sind unsichtbar – sie abzudecken, schnitte
    # Bildtext aus ("BGB" -> "GB" unter einem verirrten Komma)
    mask, hidden = [], []          # hidden: Zeichenboxen unter einem später gezeichneten Bild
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
    if len(hidden) > HIDDEN_MAX_CHARS:                 # ganze Textebene unter einem Scan: bleibt abgedeckt
        mask += hidden
    elif hidden:
        mask += [b for b, gone in zip(hidden, _invisible(page, hidden, rgb, matrix)) if not gone]
    return PageImage(rgb, scale, mask, bilder=_big_images(page))


HIDDEN_MAX_CHARS = 20         # so viele Zeichen unter Bildern gibt render_page je Seite höchstens frei: mehr ist eine
                              # Textebene unter einem Scan (ältere OCR, "Text unter Bild", auch in Streifen geteilt) –
                              # frei gegeben stünde sie neben der neuen Erkennung doppelt im PDF


def _image_draws(page):
    """Bilder in Zeichenreihenfolge: [(Nummer in der Zeichenfolge = seqno der Texte, Rechteck in pt)]."""
    try:
        return [(i, pymupdf.Rect(r)) for i, (kind, r) in enumerate(page.get_bboxlog())
                if kind in ("fill-image", "fill-imgmask")]
    except Exception:                                  # noqa: BLE001 – ohne Zeichenfolge: alles wie bisher abdecken
        return []


def _invisible(page, boxes, rgb, matrix):
    """Welche Zeichenboxen (pt) zeigen auf der gerenderten Seite nichts? Vergleich mit derselben Seite ohne Text
    (in einer Kopie entfernt): sieht der Ausschnitt gleich aus, ist das Zeichen verdeckt. Halbtransparente Bilder
    darüber lassen es durchscheinen – dann bleibt es sichtbar. -> [bool]"""
    try:
        copy = pymupdf.open()
        copy.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
        bare = copy[0]
        bare.add_redact_annot(bare.rect, fill=False)
        bare.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE)
        # ganze Seite rendern: ein Ausschnitt rastert eingebettete Bilder minimal anders (Streifenmuster)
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
    except Exception:                                  # noqa: BLE001 – im Zweifel abdecken wie bisher
        return [False] * len(boxes)


def _big_images(page):
    """Große Bilder der Seite: [(Rechteck in pt, Streckung)], Streckung = Höhe/Breite eines Bildpunkts auf der Seite
    (1 bei gedreht eingesetzten Bildern – dort wird nicht entzerrt)."""
    out = []
    try:
        infos = page.get_image_info()
    except Exception:                                  # noqa: BLE001 – kaputte Bildverweise: keine Bereiche
        return out
    area = page.rect.get_area()
    for b in infos:
        r = pymupdf.Rect(b["bbox"]) & page.rect
        if r.is_empty or r.get_area() < BILD_ANTEIL * area or not b.get("width") or not b.get("height"):
            continue
        a, bb, c, d = b["transform"][:4]
        k = 1.0
        if abs(bb) < 1e-6 * abs(a) and abs(c) < 1e-6 * abs(d) and a and d:   # achsenparallel eingesetzt
            k = (abs(d) / b["height"]) / (abs(a) / b["width"])
        out.append((tuple(r), k))
    return out


# --------------------------------------------------------------------------------------------
# Textebene schreiben
# --------------------------------------------------------------------------------------------

GLYPHLESS_TTF = HERE / "glyphless.ttf"     # unsichtbare Schrift aus Tesseract (pdf.ttf)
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
    """Legt die "GlyphLessFont" an (wie Tesseract/OCRmyPDF): jeder Zeichencode = Unicode-Wert,
    jedes Zeichen 0,5 em breit und unsichtbar. Dadurch sind Kopieren und Suchen zuverlässig."""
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


def _add_font_resource(doc, page, name, font_xref):
    """Trägt die Schrift in die Seitenressourcen ein (auch bei geerbten/indirekten Ressourcen)."""
    typ, val = doc.xref_get_key(page.xref, "Resources")
    if typ == "xref":
        res = _ref(val)
    else:
        src = val if typ == "dict" else None
        node = page.xref
        while src is None:                      # geerbte Ressourcen beim Elternknoten suchen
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
        doc.xref_set_key(page.xref, "Resources", f"{res} 0 R")
    t, v = doc.xref_get_key(res, "Font")
    if t == "xref":
        doc.xref_set_key(_ref(v), name, f"{font_xref} 0 R")
    elif t == "dict":
        doc.xref_set_key(res, f"Font/{name}", f"{font_xref} 0 R")
    else:
        doc.xref_set_key(res, "Font", f"<< /{name} {font_xref} 0 R >>")


def _same_line(a, b):
    """Steht b in Leserichtung direkt hinter a auf derselben Zeile? (-> Leerzeichen dazwischen)"""
    if a.rot != b.rot:
        return False
    if a.rot in (0, 180):
        ov = min(a.y1, b.y1) - max(a.y0, b.y0)
        return ov >= 0.5 * min(a.y1 - a.y0, b.y1 - b.y0) and (b.x0 >= a.x0 if a.rot == 0 else b.x1 <= a.x1)
    ov = min(a.x1, b.x1) - max(a.x0, b.x0)
    return ov >= 0.5 * min(a.x1 - a.x0, b.x1 - b.x0) and (b.y0 >= a.y0 if a.rot == 270 else b.y1 <= a.y1)


_DIR = {0: ((1, 0), (0, -1)), 90: ((0, -1), (-1, 0)), 180: ((-1, 0), (0, 1)), 270: ((0, 1), (1, 0))}


def assign_lines(words):
    """Fasst Wörter gleicher Leserichtung, die quer zur Leserichtung überlappen, zu sichtbaren Zeilen
    zusammen und gibt allen Wörtern einer Zeile dieselbe Zeilenbox (gemeinsame Grundlinie und Größe) –
    so bleiben Zeilen beim Kopieren zusammen, auch wenn ihre Wörter aus verschiedenen Varianten stammen."""
    def across(w):
        return (w.y0, w.y1) if w.rot in (0, 180) else (w.x0, w.x1)
    # Erkannte Formeln behalten ihre Lage: Ihre Wörter sind so hoch wie die ganze Formel (Bruch, Vektor) und gerieten
    # sonst in die Zeile einer anderen Formel daneben – auf deren Grundlinie (Notizbuch: zwei Formeln nebeneinander)
    for w in words:
        if w.var == FORMEL_VAR:
            w.lbox = (w.x0, w.y0, w.x1, w.y1)
    words = [w for w in words if w.var != FORMEL_VAR]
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
        main = [w for w in ws if across(w)[1] - across(w)[0] <= 1.6 * med] or ws   # Ausreißer (Symbole) nicht mitzählen
        lo, hi = min(across(w)[0] for w in main), max(across(w)[1] for w in main)
        for w in ws:
            if w.rot in (0, 180):
                w.lbox = (w.x0, lo, w.x1, hi)
            else:
                w.lbox = (lo, w.y0, hi, w.y1)


def insert_words(page, words, font_xref):
    """Schreibt die Wörter als unsichtbaren Text (Render-Modus 3) in den Seiteninhalt.
    Jedes Wort bekommt eine eigene Textmatrix: exakte Position, Leserichtung und Breite;
    Wörter einer Zeile teilen Grundlinie und Schriftgröße, dazwischen stehen echte Leerzeichen."""
    words = reading_order(words)
    if not words:
        return
    assign_lines(words)
    doc = page.parent
    inv = ~page.transformation_matrix          # PyMuPDF-Koordinaten -> PDF-Koordinaten
    ops = ["q", "BT", "3 Tr"]
    for k, w in enumerate(words):
        text = "".join(c for c in w.text if ord(c) < 0x10000)
        if not text:
            continue
        if k + 1 < len(words):
            text += " "     # auch vor einem Zeilenwechsel, in jeder Leserichtung: sonst kleben dicht benachbarte Wörter
                            # aneinander (senkrechte Achsenbeschriftung, quer liegende Seite: "AntwortAntwort")
        if w.rot in (0, 180):
            along, across = w.x1 - w.x0, w.y1 - w.y0
        else:
            along, across = w.y1 - w.y0, w.x1 - w.x0
        if along <= 0 or across <= 0:
            continue
        # Ursprung = Anfang der Grundlinie in Leserichtung; die Schrift reicht von dort fs nach "oben"
        origin = {0: (w.x0, w.y1), 180: (w.x1, w.y0), 90: (w.x1, w.y1), 270: (w.x0, w.y0)}[w.rot]
        fs = across
        if w.lbox:   # Höhe/Unterkante der ganzen Zeile -> alle Wörter einer Zeile auf einer Grundlinie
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
    ops += ["ET", "Q"]
    page.wrap_contents()
    _add_font_resource(doc, page, "FOcr", font_xref)
    content = _new_stream(doc, "\n".join(ops).encode("ascii"))
    xrefs = page.get_contents() + [content]
    doc.xref_set_key(page.xref, "Contents", "[" + " ".join(f"{x} 0 R" for x in xrefs) + "]")


def dominant_rotation(words):
    """Leserichtung (in ungedrehten Seitenkoordinaten), in der eindeutig die meisten Zeichen stehen.
    Das ist zugleich die /Rotate-Angabe, mit der die Seite aufrecht angezeigt wird. None = unklar."""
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
# Dokument
# --------------------------------------------------------------------------------------------

def has_invisible_text(doc):
    for page in doc:
        if any(t.get("type") == 3 for t in page.get_texttrace()):
            return True
    return False


_SHOW_OPS = {"Tj", "TJ", "'", '"'}


def _strip_content(obj, resources, visited, mode=0, stats=None):
    """Entfernt Textobjekte (BT…ET), die ausschließlich unsichtbar gezeichnet werden (Render-Modus 3), aus
    einem Inhaltsstrom; Formular-XObjekte werden mitbehandelt. Ein Textobjekt, das sichtbaren und
    unsichtbaren Text mischt, bleibt vollständig erhalten (sichtbarer Inhalt geht vor) und wird gezählt."""
    stats = stats if stats is not None else {}
    out, text_obj, in_text, stack = [], [], False, []
    shown = set()                                   # Render-Modi, mit denen im Textobjekt Text gezeigt wird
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
                if shown != {True}:                 # nur rein unsichtbare Textobjekte entfernen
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


def _ohne_alte_ebene(src, dst):
    with pikepdf.open(src) as pdf:
        visited, stats = set(), {}
        for page in pdf.pages:
            data = _strip_content(page, page.resources, visited, 0, stats)
            page.obj.Contents = pdf.make_stream(data)
        pdf.save(dst)
    return stats


def strip_old_ocr(src, dst, log):
    """Entfernt eine vorhandene unsichtbare OCR-Textebene (wie "ocrmypdf --mode strip"). Lehnt qpdf die Datei ab, wird ihr
    Seitenbaum mit PyMuPDF neu aufgebaut und noch einmal versucht – so lesen sich auch Ergebnisse von Fassungen bis
    2026-11-05 neu, deren Seitenbaum beim Speichern zusammengelegte leere Seitenknoten bekam ("Loop detected in /Pages
    structure", siehe process_pdf); sonst bliebe die alte Ebene, und der Text stünde doppelt in der Datei."""
    try:
        try:
            stats = _ohne_alte_ebene(src, dst)
        except Exception:
            neu = Path(dst).with_name("seitenbaum_neu.pdf")
            with pymupdf.open(src) as doc:
                doc.select(list(range(doc.page_count)))      # flacher Seitenbaum, jeder Knoten genau einmal
                doc.save(neu, garbage=2, deflate=True)
            stats = _ohne_alte_ebene(neu, dst)
        if stats.get("mixed"):
            log("  " + T("ACHTUNG: Sichtbarer und unsichtbarer Text sind an {n} Stellen vermischt. Dort bleibt der alte unsichtbare Text, er kann "
                         "doppelt vorkommen.", n=stats["mixed"]) + "\n")
        return True
    except Exception as e:   # z.B. beschädigter Inhaltsstrom -> alte Ebene bleibt, OCR läuft trotzdem
        log("  " + T("ACHTUNG: Die alte Textebene ließ sich nicht entfernen ({fehler}). Text kann doppelt vorkommen.", fehler=e) + "\n")
        return False


def _memory():
    """(Arbeitsspeicher, davon frei, was Windows samt Auslagerungsdatei noch zusagen kann) in Byte, sonst eine vorsichtige Annahme."""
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
    """Freier Arbeitsspeicher in Byte"""
    return _memory()[1]


def _frei_noetig(bedarf, gesamt):
    """So viel Arbeitsspeicher (Byte) muss frei sein, damit die Lesedienste bedarf bekommen: Dazu kommt ein Drittel dessen, was andere Programme belegen – so
    viel lagert Windows ohne spürbare Pause aus. Gemessen 2026-12-25 mit einem Rechner von 15 GB (der Rest gesperrt), Handschrift auf dem Prozessor: vier
    Seiten in 143, 145 und 144 s bei 4,1, 3,5 und 2,6 GB frei, sonst 144 s. Bis dahin las das Programm auf solchen Laptops meist ohne PaddleOCR."""
    return max(1.5 * 2 ** 30, (3 * bedarf - gesamt) / 2)


def _auslagerung_waechst(fehlt):
    """Verwaltet Windows die Größe der Auslagerungsdatei selbst (Voreinstellung), und ist auf ihrem Laufwerk Platz für fehlt Byte mehr? In der Registry steht
    dann "?:\\pagefile.sys" oder "D:\\pagefile.sys 0 0", bei fester Größe etwa "C:\\pagefile.sys 1024 4096"."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management") as k:
            dateien = [d.split() for d in winreg.QueryValueEx(k, "PagingFiles")[0] if d.strip()]
        selbst = [os.environ.get("SystemDrive", "C:") if d[0][0] == "?" else d[0][:2] for d in dateien if d[1:] in ([], ["0", "0"])]
        return any(shutil.disk_usage(laufwerk + "\\").free > fehlt + 2 ** 30 for laufwerk in selbst)
    except Exception:
        return False


def _speicher_fehlt(bedarf, gesamt, frei, zusagbar):
    """None, wenn der Arbeitsspeicher für Lesedienste reicht, die bedarf Byte brauchen, sonst (frei, nötig) für den Hinweis. Ist weniger frei, muss Windows
    den Rest auch zusagen können. Verwaltet es die Auslagerungsdatei selbst, wächst sie dafür mit (gemessen mit 15 GB, davon 2,6 frei: vier Seiten in 216 s,
    als nur noch 1 GB zusagbar war, sonst in 211 s)."""
    noetig = _frei_noetig(bedarf, gesamt)
    if frei >= bedarf:
        return None
    if frei < noetig:
        return frei, noetig
    return None if zusagbar >= bedarf or _auslagerung_waechst(bedarf - zusagbar) else (min(frei, zusagbar), bedarf)


PAGE_BYTES_PER_PIXEL = 30     # Speicherspitze je Bildpunkt des größten Arbeitsbildes (Farbbild, Graustufen,
                              # Masken, Komponenten-Nummern, Varianten, Tesseract-Prozesse) – exakt gemessen
                              # (Windows-Job-Objekt, A4 bis A0, gerade und schief): höchstens 28 Byte beim
                              # größten Bild (A0-Scan 300 dpi, 120 MP); 30 mit Reserve
DESKEW_GROW = 1.2             # Zielfläche beim Geradestellen (bis 6°) ist bis zu 20 % größer


def _page_memory(width, height, dpi):
    """Geschätzte Speicherspitze (Byte) beim Bearbeiten einer Seite (Größe in pt), gerastert mit dpi – vorab
    berechenbar, ohne die Seite zu rendern. Das größte Arbeitsbild ist das Raster selbst (Scans in nativer
    Auflösung, bis 600 dpi) oder das Erkennungsbild (MAIN_DPI, bei niedrig aufgelösten Scans hochskaliert) –
    samt Rand für das Geradestellen."""
    area = width * height / 72 ** 2                    # Quadratzoll
    work = max(area * dpi ** 2, min(area * MAIN_DPI ** 2, MAX_MPIXELS * 1e6))
    return PAGE_BYTES_PER_PIXEL * min(DESKEW_GROW * work, RENDER_MPIXELS * 1e6) + 0.1 * 2 ** 30


def _out_of_memory(e):
    """Fehler wegen Speichermangel? NumPy: MemoryError; OpenCV ("Insufficient memory") und MuPDF beim Rendern
    ("malloc (N bytes) failed"): an der Meldung; Tesseract: OcrOutOfMemory (alle Lesungen der Seite am
    Speicher gescheitert). Andere Fehler (z.B. beschädigte PDF) sind kein Speichermangel."""
    if isinstance(e, (MemoryError, OcrOutOfMemory)):
        return True
    return isinstance(e, (cv2.error, RuntimeError, pymupdf.mupdf.FzErrorBase)) and bool(_OOM_TEXT.search(str(e)))


def _release(e):
    """Gibt frei, was eine abgefangene Ausnahme noch festhält: Ihr Traceback verweist auf die Aufrufrahmen der
    gescheiterten Seite und damit auf deren (großes) Seitenbild – das soll vor dem Neuversuch weg sein."""
    traceback.clear_frames(e.__traceback__)
    e.__traceback__ = e.__context__ = e.__cause__ = None
    gc.collect()


def _ocr_page_low_memory(page, rotation, pool, threads, fast, log, i, fraktur="auto"):
    """Notfall bei Speichermangel: Seite allein und mit halber Auflösung (ein Viertel der Bildpunkte) lesen.
    Läuft nur, wenn keine andere Seite in Arbeit ist – die Pixelgrenzen gelten solange für das ganze Programm."""
    global MAX_MPIXELS, RENDER_MPIXELS
    old = MAX_MPIXELS, RENDER_MPIXELS
    dpi = _render_dpi(page)
    area = page.rect.width * page.rect.height / 72 ** 2
    work = max(area * dpi ** 2, min(area * MAIN_DPI ** 2, MAX_MPIXELS * 1e6))
    RENDER_MPIXELS = min(RENDER_MPIXELS, area * dpi ** 2 / 4e6)
    MAX_MPIXELS = min(MAX_MPIXELS, work / 4e6)
    log("  " + T("ACHTUNG: Zu wenig Arbeitsspeicher für Seite {seite}, sie wird mit halber Auflösung gelesen.", seite=i + 1) + "\n")
    try:
        pimg = render_page(page)
        pimg.rotation = rotation
        pimg.fraktur_modus = fraktur
        return ocr_page(pimg, pool, threads, fast)[0]
    except Exception as e:                                         # noqa: BLE001
        if _out_of_memory(e):
            raise OcrError(T("Zu wenig Arbeitsspeicher für Seite {seite}. Bitte andere Programme schließen und erneut versuchen.", seite=i + 1)) from e
        raise
    finally:
        MAX_MPIXELS, RENDER_MPIXELS = old


class Stufenzeiten:
    """Rechenzeit je Stufe eines Dokuments fürs Protokoll – um zu sehen, welche Stufe die Laufzeit bestimmt.
    Parallel bearbeitete Seiten werden addiert (die Summe kann daher die Wanduhrzeit übersteigen)."""
    NAMEN = (("render", "Rendern"), ("s1", "Hauptlesung"), ("osd", "Ausrichtung/Schrift"), ("s2", "Nachlese"),
             ("nach", "Nachbearbeitung"), ("bereiche", "Fraktur/Entzerren"), ("p_warten", "Warten auf PaddleOCR"),
             ("p", "PaddleOCR"), ("formeln", "Formeln"), ("vl", "Handschrift"), ("abgleich", "Abgleich"),
             ("vorlage", "Wiederkehrendes"),
             ("schreiben", "Textebene"),
             ("speichern", "Speichern"))

    def __init__(self):
        self.lock = threading.Lock()
        self.t = collections.Counter()
        self.seiten_ohne_paddle = self.seiten_gleich = 0

    def neu(self):
        with self.lock:
            self.t.clear()
            self.seiten_ohne_paddle = self.seiten_gleich = 0

    def add(self, stufe, sekunden):
        with self.lock:
            self.t[stufe] += sekunden

    def seit(self, stufe, t0):
        """Zeit seit t0 (time.perf_counter) der Stufe zurechnen; gibt die aktuelle Zeit zurück (für Ketten)."""
        now = time.perf_counter()
        self.add(stufe, now - t0)
        return now

    def text(self):
        with self.lock:
            teile = [f"{T(name)} {self.t[k]:.0f} s" for k, name in self.NAMEN if self.t[k] >= 0.5]
        return ", ".join(teile) or "–"


ZEITEN = Stufenzeiten()       # für das gerade bearbeitete Dokument (process_pdf setzt es zurück)


Arbeit = collections.namedtuple("Arbeit", "seite text anteil ort")
Arbeit.__doc__ = """Eine Seite in Arbeit (Fortschritt.stand): Seitennummer ab 1, Tätigkeit, Anteil der Seite 0..1, ort: "cpu"
(Prozessor), "gpu" (Grafikkarte) oder "warten" (wartet auf einen Lesedienst)."""


class Fortschritt:
    """Fortschritt der Seiten eines Laufs – von den Seiten-Threads gemeldet (melde), vom Hauptthread gelesen
    (stand). Eine Seite besteht aus Teilen: "s1" Hauptlesung, "s2" Nachlese und Prüfung, im Folienmodus dazu die
    Lesedienste "f" Formeln, "p" PaddleOCR und "v" PaddleOCR-VL (Grafikkarte) – in dieser Reihenfolge; welche davon
    kommen, steht beim Beginn der Seite fest (beginne). Ein Teil, der dann doch entfällt (kein Text auf der Seite,
    PaddleOCR lohnt nicht), wird übersprungen, und die Seite springt vor. Wie lange ein Teil dauert, wird aus den
    fertigen Teilen dieses Laufs gemittelt (bis dahin aus Messwerten, ERWARTET); der Anteil einer Seite ist die
    erwartete Dauer der fertigen Teile plus der Anteil des laufenden Teils, geteilt durch die erwartete Dauer aller
    Teile. Innerhalb von "s1" und "s2" zählen die fertigen Arbeitsschritte (Lesarten, Nachlese-Aufträge); die
    Lesedienste melden keine Zwischenstände – dort zählt die Lesezeit (ab "uhr", nicht das Warten auf andere Seiten)
    im Verhältnis zur erwarteten Dauer. Der Anteil steigt nur, und eine Seite erreicht 100 % erst, wenn sie fertig ist.
    Früher kannte die Seite die Dienste nicht vorab (Hochformat) und zählte alle drei als einen Teil, dessen Uhr bei
    jedem Dienst neu anlief: Seiten standen dann während Formeln, VL und PaddleOCR bei 99 %."""
    ERWARTET = {"s1": 3.0, "s2": 2.0, "f": 8.0, "v": 20.0, "p": 5.0}   # s je Teil (A4-Seite, mittlerer Rechner)
    TEXT = {"s1": "Hauptlesung", "s2": "Nachlese", "f": "Formeln", "v": "Handschrift", "p": "PaddleOCR"}
    DIENSTE = ("f", "v", "p")         # Teile in einem Lesedienst: ihre Dauer zählt erst, wenn er die Seite liest

    def __init__(self):
        self.lock = threading.Lock()
        self.dauer = {t: [] for t in self.ERWARTET}       # gemessene Dauer fertiger Teile
        self.seiten = {}

    def _erwartung(self, teil):
        d = self.dauer[teil][-10:]
        return max(0.05, sum(d) / len(d)) if d else self.ERWARTET[teil]

    def beginne(self, i, teile):
        now = time.monotonic()
        with self.lock:
            self.seiten[i] = dict(teile=list(teile), erw={t: self._erwartung(t) for t in teile}, teil=teile[0],
                                  anteil=0.0, text=self.TEXT[teile[0]], start=now, uhr=False, hoch=0.0,
                                  beginn=now, paddle=False, ort="cpu")

    def fuer(self, i):
        """Meldefunktion einer Seite: report(teil, anteil, text=None, uhr=False, ort=None)."""
        return lambda teil, anteil=0.0, text=None, uhr=False, ort=None: self.melde(i, teil, anteil, text, uhr, ort)

    def _messen(self, s, now):
        if s["teil"] not in self.DIENSTE or s["uhr"]:   # (nie gelesen, etwa aus dem Zwischenspeicher: zählt nicht)
            self.dauer[s["teil"]].append(now - s["start"])

    def melde(self, i, teil, anteil=0.0, text=None, uhr=False, ort=None):
        """uhr=True: ab jetzt liest ein Lesedienst diese Seite (vorher wartet sie auf ihn); ort: "cpu" oder "gpu"."""
        now = time.monotonic()
        with self.lock:
            s = self.seiten.get(i)
            if s is None:
                return
            if teil != s["teil"]:
                self._messen(s, now)
                if teil not in s["teile"]:                 # (nicht vorab angekündigt: hinter dem laufenden Teil)
                    s["teile"].insert(s["teile"].index(s["teil"]) + 1, teil)
                    s["erw"][teil] = self._erwartung(teil)
                # (übersprungene Teile davor zählen in stand als erledigt; zurück zu "s1" – volle Lesung nach einem
                # Fehler des Dienstes – senkt den Anteil nicht: er steigt nur)
                s.update(teil=teil, start=now, anteil=0.0, uhr=False,
                         ort="warten" if teil in self.DIENSTE else "cpu")
            if uhr:                                        # ab jetzt läuft die Zeit (der Dienst liest diese Seite)
                s.update(start=now, uhr=True, paddle=True, ort=ort or "cpu")
            elif ort:                                      # (etwa: der Dienst startet erst)
                s["ort"] = ort
            s["anteil"] = max(s["anteil"], min(anteil, 1.0))
            s["text"] = text or self.TEXT[teil]

    def ende(self, i):
        """Seite fertig -> (Dauer in s, mit PaddleOCR gelesen?) oder None"""
        now = time.monotonic()
        with self.lock:
            s = self.seiten.pop(i, None)
            if s is None:
                return None
            self._messen(s, now)
            return now - s["beginn"], s["paddle"]

    def stand(self):
        """-> (Summe der Anteile aller laufenden Seiten, [Arbeit, …] nach Seiten geordnet)"""
        now = time.monotonic()
        with self.lock:
            total, aktiv = 0.0, []
            for i, s in sorted(self.seiten.items()):
                erw, teile = s["erw"], s["teile"]
                anteil, text = s["anteil"], s["text"]
                if s["uhr"]:
                    t = now - s["start"]
                    x = t / erw[s["teil"]]                 # linear, gegen Ende (Schätzung überschritten) langsamer
                    anteil = max(anteil, x if x <= 0.9 else 0.9 + 0.09 * (1 - math.exp(-3 * (x - 0.9))))
                    text += f" ({t:.0f} s)"
                k = teile.index(s["teil"])
                frac = (sum(erw[t] for t in teile[:k]) + erw[s["teil"]] * anteil) / sum(erw[t] for t in teile)
                s["hoch"] = max(s["hoch"], min(frac, 0.99))
                total += s["hoch"]
                aktiv.append(Arbeit(i + 1, text, s["hoch"], s["ort"]))
            return total, aktiv


def _process_doc(doc, progress, cancel, auto_rotate, fast=False, log=print, dienst=None, activity=None,
                 fraktur="auto", formeln=False, vl=None):
    """dienst: PaddleOCR-Lesedienst des Folienmodus (sonst None). progress(erledigte Seiten, Seiten) mit
    Bruchteilen laufender Seiten; activity([Arbeit, …]) für die gerade bearbeiteten Seiten."""
    _aborted.clear()
    threading.Thread(target=lexicon.available, daemon=True).start()   # lädt die Wortlisten neben der ersten Seite
    n = len(doc)
    cpu = os.cpu_count() or 4
    page_workers = max(1, min(n, cpu // 2))
    threads = max(1, min(4, cpu // (page_workers * 2)))
    # OpenCV verteilt jede Bildoperation sonst auf alle Kerne – neben parallelen Seiten und Tesseract-Prozessen kostet
    # das nur zusätzliche Rechenzeit (gemessen rund ein Drittel der Python-Rechenzeit, Ergebnis gleich)
    cv2.setNumThreads(threads)
    # Speicher: gleichzeitig im Speicher sind nur so viele Seiten (gerendert oder in Arbeit), wie in den halben
    # freien Arbeitsspeicher passen – nach ihrer tatsächlichen Rastergröße, berechnet *bevor* gerendert wird.
    # Bei Großformaten und hoch aufgelösten Scans laufen also weniger Seiten parallel, statt die Auflösung zu
    # senken. Eine Seite, die allein schon mehr braucht, läuft allein (mit Hinweis im Protokoll); reicht der
    # Speicher dann tatsächlich nicht, wird sie mit halber Auflösung wiederholt (_ocr_page_low_memory).
    # Folienmodus: der PaddleOCR-Lesedienst belegt (ab seiner ersten Seite) einen festen Block, gemessen samt
    # Modellstart und größtem Seitenbild – er wird vorab abgezogen; die Bilder für PaddleOCR zählen je Seite mit.
    # (laufen die Dienste schon seit einer früheren Datei des Laufs, zählt ihr Speicher wie bei neuen Diensten nur über
    # dienst.speicher() – sonst zögen ihn beide Angaben ab)
    avail = _available_memory() + (dienst.belegt() if dienst is not None else 0)
    budget = 0.5 * avail if dienst is None else max(0.5 * avail - dienst.speicher(), 0.25 * avail)
    rotations = [p.rotation for p in doc]
    lese_lage = _lesedrehung(doc, rotations, threads, log)
    stand = Fortschritt()
    gleiche = GleicheSeiten()

    def run_page(i, teile, func, *args):
        stand.beginne(i, teile)
        return func(*args, report=stand.fuer(i))
    font_xref = add_text_font(doc)
    total_words = 0

    def schreiben(i, words, vorlage=()):
        """Textebene der Seite i schreiben (die Seite hat noch Drehung 0) und ihre Drehung setzen. vorlage: Schrift der
        Folienvorlage als eigener Textblock danach (eigene Zeilen, beim Kopieren nach dem Inhalt der Folie)."""
        nonlocal total_words
        page = doc[i]
        t_schreiben = time.perf_counter()
        insert_words(page, words, font_xref)
        if vorlage:
            insert_words(page, vorlage, font_xref)
        ZEITEN.seit("schreiben", t_schreiben)
        rot = rotations[i]
        if auto_rotate:
            dom = dominant_rotation(list(words) + list(vorlage))
            if dom is not None:
                rot = dom
        page.set_rotation(rot)
        total_words += len(words) + len(vorlage)
    with ThreadPoolExecutor(cpu) as tess_pool, ThreadPoolExecutor(page_workers) as page_pool:
        pending = []                  # (Seite, Auftrag, Speicherbedarf)
        # Seite -> Speicher, den sie nach ihrer Hauptlesung noch belegt (Seitenbilder), während sie auf die Lesedienste
        # wartet (PageImage.leicht). Gezählt wurde sonst bis zum Ende der Seite die Spitze der Hauptlesung: Bei großen
        # Seiten (Fotos, Hefte) lief dann nur eine Seite zugleich, und Prozessor und Grafikkarte warteten abwechselnd
        # aufeinander (15 Heftseiten: 639 s, eine Seite nach der anderen).
        leicht = {}
        planned = {}                  # Seite -> (Rasterauflösung, Speicherbedarf), einmal berechnet
        next_page = 0
        render_waits = False          # Rendern scheiterte am Speicher: erst nach der nächsten fertigen Seite neu
        inventar = folienmodus.Bildinventar(doc) if dienst is not None else None   # Bilder samt Logo der Vorlage
        # Folienvorlage (Logo, Fußzeile als Bild): Auf Folien (Anzeige im Querformat) liest die Erkennung ihre Schrift auf jeder
        # Folie neu; in beiden Modi wird sie über alle Folien vereinheitlicht (folienmodus.Vorlagenschrift), solche Folien
        # werden darum erst am Ende geschrieben. Der Folienmodus schneidet die Vorlage außerdem für PaddleOCR weg.
        quer = [(p.cropbox.width > p.cropbox.height) != (lese_lage[k] % 180 == 90) for k, p in enumerate(doc)]
        vorlagen = folienmodus.folienvorlagen(doc) if dienst is not None or any(quer) else folienmodus.KEINE_VORLAGE
        vorlagenschrift = (folienmodus.Vorlagenschrift(vorlagen.schrift, genau=lambda w: w.var != PADDLE_VAR)
                           if vorlagen.schrift is not None and any(quer)
                           and (vorlagen.schrift < folienmodus.RAHMEN_WEISS).any() else None)
        bildseiten = sum(inventar.eigener_bildinhalt(p) for p in doc) if dienst is not None else 0
        if dienst is not None:
            dienst.seiten = bildseiten
        vl_an = _vl_an(dienst, vl)
        mit_gpu = vl_an and folienmodus.vl_verfuegbar()       # sonst liest nur die Handschrift ein Modell, auf dem Prozessor
        if mit_gpu and ZEILEN_GPU:
            dienst.zeilen_auf_gpu()            # Start im Hintergrund, während die ersten Seiten gelesen werden
        if formeln and mit_gpu and FORMELN_GPU:
            dienst.formeln_auf_gpu()           # ebenso
        if vl_an and bildseiten:
            dienst.vl_vorstarten()             # ebenso (Seiten mit eigenem Bildinhalt liest das Modell fast immer mit)

        def submit_more():
            nonlocal next_page, render_waits
            while next_page < n and len(pending) < page_workers + 1 and not render_waits:
                page = doc[next_page]
                page.set_rotation(0)
                if next_page not in planned:
                    dpi = _render_dpi(page)
                    need = _page_memory(page.rect.width, page.rect.height, dpi)
                    # Folienmodus: PaddleOCR nur auf Seiten mit eigenem Bildinhalt (nicht auf reinen Textfolien,
                    # deren einziges Bild das Logo der Vorlage ist) – dort entfällt auch sein 200-dpi-Bild
                    paddle = dienst is not None and inventar.eigener_bildinhalt(page)
                    # Formeln: auch auf Seiten, deren Handschrift Vektorzeichnung ist (Notiz-Apps), neben echtem Text
                    nur_formeln = FORMELN_AUF_ZEICHNUNG and formeln and dienst is not None and not paddle and \
                        folienmodus.viel_zeichnung(page)
                    if paddle or nur_formeln:
                        need += folienmodus.bild_speicher(page.rect.width, page.rect.height)
                    planned[next_page] = dpi, need, paddle or nur_formeln, nur_formeln
                dpi, need, paddle, nur_formeln = planned[next_page]
                if pending and sum(leicht.get(i, m) for i, _, m in pending) + need > budget:
                    return                    # erst rendern, wenn eine laufende Seite fertig (oder leicht) ist
                if need > budget:
                    log("  " + T("Hinweis: Seite {seite} braucht etwa {gb} GB Arbeitsspeicher (frei: {frei} GB) und wird allein bearbeitet.", seite=next_page + 1,
                                 gb=komma(need / 2 ** 30), frei=komma(_available_memory() / 2 ** 30)) + "\n")
                try:
                    t_render = time.perf_counter()
                    pimg = render_page(page, dpi)  # nur im Hauptthread (PyMuPDF ist nicht threadsicher)
                    ZEITEN.seit("render", t_render)
                except Exception as e:                             # noqa: BLE001
                    if not _out_of_memory(e):
                        raise                                      # z.B. beschädigte Seite: normal melden
                    _release(e)
                    if pending:
                        render_waits = True       # erneut versuchen, sobald eine laufende Seite fertig ist
                        return
                    # nichts anderes in Arbeit: gleich hier allein mit halber Auflösung lesen
                    fut = Future()
                    fut.set_result((_ocr_page_low_memory(page, lese_lage[next_page], tess_pool, threads, fast,
                                                         log, next_page, fraktur), {}))
                    pending.append((next_page, fut, need))
                    next_page += 1
                    continue
                pimg.rotation = lese_lage[next_page]
                pimg.fraktur_modus = fraktur
                pimg.formeln, pimg.nur_formeln = formeln and dienst is not None, nur_formeln
                pimg.vl = vl_an
                pimg.gleiche = gleiche
                if dienst is None:
                    job = page_pool.submit(run_page, next_page, ("s1", "s2"), ocr_page, pimg, tess_pool, threads,
                                           fast)
                else:                         # eigenes Bild für PaddleOCR (200 dpi; ebenfalls im Hauptthread)
                    small = None
                    if not paddle:
                        ZEITEN.seiten_ohne_paddle += 1
                    else:
                        try:
                            t_render = time.perf_counter()
                            small = render_page(page, folienmodus.paddle_dpi(page.rect.width, page.rect.height))
                            small.vorlage = vorlagen.rahmen
                            ZEITEN.seit("render", t_render)
                        except Exception as e:                     # noqa: BLE001
                            if not _out_of_memory(e):
                                raise
                            _release(e)               # Seite dann ohne PaddleOCR
                    # Die Lesedienste zählen von Anfang an mit, in ihrer Reihenfolge in ocr_page_folie (Formeln,
                    # PaddleOCR, PaddleOCR-VL) – sonst sähe die Seite schon nach der Nachlese fertig aus. Entfällt einer
                    # (keine Tinte; im Hochformat lohnt PaddleOCR oft nicht), springt die Seite vor.
                    quer = (page.rect.width > page.rect.height) != (lese_lage[next_page] % 180 == 90)
                    teile = ("s1", "s2")
                    if small is not None:
                        teile += (("f",) if pimg.formeln else ()) + (("p",) if not nur_formeln else ()) \
                            + (("v",) if pimg.vl and not nur_formeln else ())
                    # Folien (Anzeige im Querformat) liest PaddleOCR immer mit
                    if quer and small is not None:
                        dienst.vorstarten(bildseiten)     # Modelle laden, während diese Seite gelesen wird
                        pimg.kurz = not fast and dienst.liest()   # (ist PaddleOCR ausgefallen, gleich die volle Lesung)
                    rest = pimg.rgb.nbytes + (small.rgb.nbytes * 2 if small is not None else 0) + 2 ** 26
                    pimg.leicht = lambda i=next_page, rest=rest: leicht.__setitem__(i, rest)
                    job = page_pool.submit(run_page, next_page, teile, ocr_page_folie, pimg, tess_pool, threads,
                                           fast, dienst, small)
                    del small
                pending.append((next_page, job, need))
                del job
                del pimg
                next_page += 1

        submit_more()
        done_pages = 0
        last = (None, None)           # zuletzt gemeldeter Fortschritt und Tätigkeiten
        while pending:
            if cancel and cancel():
                # Wartende Aufträge verwerfen, laufende Tesseract-Aufrufe und PaddleOCR sofort beenden – beim
                # Verlassen der with-Blöcke wird noch auf die laufenden Seiten gewartet, und die sollen nicht
                # erst nach einer Zeitüberschreitung zurückkehren
                page_pool.shutdown(wait=False, cancel_futures=True)
                tess_pool.shutdown(wait=False, cancel_futures=True)
                kill_running()                # zuerst: Seiten ohne Antwort von PaddleOCR holen dann nichts mehr nach
                if dienst is not None:
                    dienst.abbrechen()
                if activity:
                    activity([])
                raise OcrError(T("Abgebrochen"))
            # Fertige Seiten sofort übernehmen (auch außer der Reihe) – eine langsame Seite hält die
            # anderen nicht auf, und die nächste Seite kann schon gerendert werden
            finished = wait([f for _, f, _ in pending], timeout=0.25, return_when=FIRST_COMPLETED).done
            done = [p for p in pending if p[1] in finished]
            del finished
            while done:
                i, fut, _ = item = done.pop(0)
                pending.remove(item)
                del item
                low_memory = False
                try:
                    words, _ = fut.result()
                except OcrTimeout as e:                            # alle Hauptvarianten hängen
                    log("  " + T("ACHTUNG: Seite {seite} konnte nicht gelesen werden ({fehler}) und bleibt ohne Text.", seite=i + 1, fehler=e) + "\n")
                    words = []
                except Exception as e:                             # noqa: BLE001
                    if not _out_of_memory(e):
                        raise
                    _release(e)                                    # Bild der gescheiterten Lesung freigeben
                    low_memory = True
                if low_memory:
                    del fut                                        # (hält die Ausnahme der Seite fest)
                    wait([f for _, f, _ in pending])               # erst alle anderen Seiten fertig werden lassen
                    for _, other, _ in pending:                    # ebenfalls am Speicher gescheiterte Seiten:
                        e = other.exception()                      # deren Bilder auch freigeben (sie werden
                        if e is not None and _out_of_memory(e):    # danach ebenso wiederholt)
                            _release(e)
                        del e
                    gc.collect()
                    try:
                        words = _ocr_page_low_memory(doc[i], lese_lage[i], tess_pool, threads, fast, log, i, fraktur)
                    except OcrTimeout as e:
                        log("  " + T("ACHTUNG: Seite {seite} konnte nicht gelesen werden ({fehler}) und bleibt ohne Text.", seite=i + 1, fehler=e) + "\n")
                        words = []
                render_waits = False                               # Speicher frei geworden
                spaeter = False
                if quer[i] and vorlagenschrift is not None:
                    t_vorlage = time.perf_counter()
                    spaeter = vorlagenschrift.nimm(i, words, doc[i])   # am Ende schreiben, mit einheitlicher Vorlagenschrift
                    ZEITEN.seit("vorlage", t_vorlage)
                if not spaeter:
                    schreiben(i, words)
                done_pages += 1
                info = stand.ende(i)
                if info:
                    how = ([f"{info[0]:.0f} s"] + ([T("mit PaddleOCR")] if info[1] else [])
                           + (["Fraktur"] if any(w.var == FRAKTUR_VAR for w in words) else [])
                           + ([T("Bild entzerrt")] if any(w.var == ENTZERRT_VAR for w in words) else []))
                    log("  " + Tn(len(words), "Seite {seite}: {n} Wort ({wie})", "Seite {seite}: {n} Wörter ({wie})", seite=i + 1, wie=", ".join(how)) + "\n")
            submit_more()
            part, aktiv = stand.stand()
            if progress and done_pages + part != last[0]:
                progress(done_pages + part, n)
            if activity and aktiv != last[1]:
                activity(aktiv)
            last = done_pages + part, aktiv
    if activity:
        activity([])
    ZEITEN.seiten_gleich = gleiche.treffer
    if vorlagenschrift is not None and vorlagenschrift.seiten:
        t_vorlage = time.perf_counter()
        try:
            fertig = vorlagenschrift.woerter()
        except Exception:                                  # noqa: BLE001 – dann jede Folie mit ihren eigenen Lesungen
            fertig = {i: (s[1], s[0]) for i, s in sorted(vorlagenschrift.seiten.items())}
            vorlagenschrift.stellen = 0
        ZEITEN.seit("vorlage", t_vorlage)
        for i, (ws, vw) in fertig.items():
            schreiben(i, ws, vw)
        if vorlagenschrift.stellen:
            log("  " + T("Wiederkehrende Schrift (Logo o. Ä.): {n} Stellen auf allen Seiten einheitlich gelesen", n=vorlagenschrift.stellen) + "\n")
    return n, total_words


class Lesesitzung:
    """Die Lesedienste des Folienmodus (PaddleOCR, Formelerkennung, PaddleOCR-VL) für alle Dateien eines Laufs: Sie laden
    ihre Modelle einmal statt für jede Datei (PaddleOCR-VL rund eine Minute) und enden mit der Sitzung. Gelesen wird wie
    mit neuen Diensten je Datei (folienmodus.Lesedienste.neue_datei). Ohne Sitzung (Prüfwerkzeuge) beginnt jede Datei
    mit neuen Diensten.

        with Lesesitzung() as sitzung:
            for … : process_pdf(…, sitzung=sitzung)"""

    def __init__(self):
        self.dienst = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def weiter(self):
        """Die noch laufenden Dienste der vorigen Datei, oder None (keine, oder nach einem Abbruch beendet)."""
        if self.dienst is not None and self.dienst.beendet:
            self.close()
        return self.dienst

    def close(self):
        d, self.dienst = self.dienst, None
        if d is not None:
            d.close()


def process_pdf(src, dst, log=print, progress=None, cancel=None, auto_rotate=True, fast=False, folien=False,
                activity=None, fraktur="auto", formeln=False, vl=None, sitzung=None):
    """OCR für eine PDF-Datei. progress(erledigt, seiten) meldet laufend den Fortschritt in Seiten (mit
    Bruchteilen der gerade bearbeiteten Seiten, siehe Fortschritt), activity([Arbeit, …]) was gerade bearbeitet wird;
    cancel() -> True bricht ab. folien: Folienmodus (zusätzlich PaddleOCR, siehe
    folienmodus.py). fraktur: "auto" (Fraktur-Seiten erkennt die Schrifterkennung), "immer" (jede Seite
    zusätzlich mit dem Fraktur-Modell, die bessere Lesung gilt), "aus". formeln: im Folienmodus zusätzlich Formeln
    erkennen (PP-FormulaNet; lesbarer Text statt der zerlegten Lesung). vl: im Folienmodus zusätzlich PaddleOCR-VL auf
    der Grafikkarte, wenn eingerichtet (Ordner "paddle_gpu"); None: Umgebungsvariable PDF_OCR_VL. sitzung: Lesesitzung
    eines Laufs über mehrere Dateien (die Dienste laufen danach weiter). Gibt (seiten, wörter) zurück."""
    if fraktur not in ("auto", "immer", "aus"):
        raise ValueError(f"fraktur: auto, immer oder aus, nicht {fraktur!r}")
    if not TESSERACT.exists():
        raise OcrError(T("Tesseract nicht gefunden: {pfad}", pfad=TESSERACT))
    for lang in (LANG,):
        if not (TESSDATA / f"{lang}.traineddata").exists():
            raise OcrError(T("Sprachdatei fehlt: {pfad}", pfad=TESSDATA / (lang + ".traineddata")))
    if not GLYPHLESS_TTF.is_file():
        raise OcrError(T("Datei fehlt: {pfad}", pfad=GLYPHLESS_TTF))
    if not lexicon.hauptliste().is_file():
        raise OcrError(T("Wortliste fehlt: {pfad}", pfad=lexicon.hauptliste()))

    ZEITEN.neu()
    with tempfile.TemporaryDirectory() as tmp:
        doc = pymupdf.open(src)
        try:
            if doc.needs_pass:
                raise OcrError(T("Die PDF ist passwortgeschützt."))
            if has_invisible_text(doc):
                log("  " + T("Die vorhandene OCR-Textebene wird ersetzt.") + "\n")
                stripped = Path(tmp) / "stripped.pdf"
                if strip_old_ocr(src, stripped, log):
                    doc.close()
                    doc = pymupdf.open(stripped)
            if fraktur == "immer" and FRAKTUR_LANG:
                log("  " + T("Fraktur: Jede Seite wird zusätzlich mit dem Fraktur-Modell gelesen.") + "\n")
            elif fraktur != "aus" and not FRAKTUR_LANG:
                log("  " + T("Hinweis: Kein Fraktur-Modell in tessdata, Fraktur wird nur normal gelesen.") + "\n")
            if doc.get_sigflags() > 0:
                log("  " + T("Hinweis: Die PDF ist digital signiert. Die Signatur gilt nur für das Original, nicht für die Kopie.") + "\n")
            dienst = None
            if folien:
                ok, why = folienmodus.verfuegbar()
                alt = sitzung.weiter() if sitzung is not None else None
                # frei wie ohne laufende Dienste: Was die Dienste der Sitzung belegen, gäben sie ohne Sitzung jetzt frei
                gesamt, free, zusagbar = _memory()
                belegt = alt.belegt() if alt is not None else 0
                free, zusagbar = free + belegt, zusagbar + belegt
                fehlt = _speicher_fehlt(folienmodus.PADDLE_RESERVE, gesamt, free, zusagbar) if ok else None
                if fehlt:
                    # PaddleOCR braucht für eine Seite bis zu PADDLE_RESERVE – darunter verdrängte es das Programm
                    # selbst oder lagerte stark aus; also gar nicht erst starten
                    if alt is not None:
                        sitzung.close()
                    log("  " + T("Hinweis: Zu wenig freier Arbeitsspeicher für PaddleOCR (frei: {frei} GB, nötig etwa {gb} GB). Gelesen wird ohne PaddleOCR; "
                                 "andere Programme zu schließen hilft.", frei=komma(fehlt[0] / 2 ** 30), gb=komma(fehlt[1] / 2 ** 30)) + "\n")
                elif ok:
                    if alt is not None:
                        dienst = alt
                        dienst.neue_datei(log, free)
                    else:
                        dienst = folienmodus.Lesedienste(log, free)
                        if sitzung is not None:
                            sitzung.dienst = dienst
                    dienst.mit_formeln = formeln
                    dienst.mit_handschrift = _vl_an(dienst, vl) and not folienmodus.vl_verfuegbar()
                    fehlt = dienst.mit_handschrift and _speicher_fehlt(folienmodus.PADDLE_RESERVE + folienmodus.HS_RESERVE, gesamt, free, zusagbar)
                    if fehlt:
                        dienst.mit_handschrift = vl = False
                        log("  " + T("Hinweis: Zu wenig freier Arbeitsspeicher für die Handschrift (frei: {frei} GB, nötig etwa {gb} GB). Gelesen wird ohne "
                                     "GLM-OCR; andere Programme zu schließen hilft.", frei=komma(fehlt[0] / 2 ** 30), gb=komma(fehlt[1] / 2 ** 30)) + "\n")
                else:
                    log("  " + T("Hinweis: {grund} Gelesen wird ohne PaddleOCR.", grund=why) + "\n")
            cv_threads = cv2.getNumThreads()
            try:
                n, total_words = _process_doc(doc, progress, cancel, auto_rotate, fast, log, dienst, activity,
                                              fraktur, formeln and dienst is not None, vl)
            finally:
                cv2.setNumThreads(cv_threads)              # (_process_doc setzt sie passend zur Zahl der Seiten)
                if dienst is not None and sitzung is None:
                    dienst.close()
            t_speichern = time.perf_counter()
            # garbage=2, nicht 3: Stufe 3 legt gleiche Objekte zusammen, auch gleiche leere Seitenknoten (Teil-Export aus
            # PowerPoint mit Acrobat PDFMaker), die dann mehrfach im Seitenbaum stehen – qpdf/pikepdf und strenge Programme
            # lehnen die Datei ab ("Loop detected in /Pages structure"), Browser zeigen sie trotzdem an
            doc.save(dst, garbage=2, deflate=True)
            ZEITEN.seit("speichern", t_speichern)
            log("  " + T("Rechenzeit nach Stufen (parallele Seiten addiert): {zeiten}", zeiten=ZEITEN.text()) + "\n")
            if ZEITEN.seiten_gleich:
                log("  " + T("{k} von {n} Seiten haben dieselben Bilder wie eine frühere und wurden nicht noch einmal gelesen", k=ZEITEN.seiten_gleich, n=n) + "\n")
            if dienst is not None and ZEITEN.seiten_ohne_paddle:
                log("  " + T("PaddleOCR nicht nötig auf {k} von {n} Seiten (kein Bild mit eigenem Inhalt)", k=ZEITEN.seiten_ohne_paddle, n=n) + "\n")
        finally:
            doc.close()     # sonst bleibt die Zwischendatei gesperrt (Windows)
    return n, total_words
