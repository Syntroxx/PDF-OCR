"""PDF-OCR: puts an invisible, searchable text layer over every word of a PDF.

The recognition is done by engine.py (Tesseract with several coordinated variants, dictionary correction,
automatic deskewing). The original stays unchanged; the results are kept in a temporary folder, saved right
next to the original (setting "auto_save"), never overwriting an existing file, and can be saved anywhere
with "Export".
The window (building blocks in widgets.py): the command bar at the top, the files on the left, the chosen document on the right (preview.py), and at the
bottom status, progress and, if wanted, details. The settings are a page of their own (settings_view.py).
If a module is missing (PaddleOCR, formulas, handwriting), the setting that needs it downloads it (modules.py).
The texts here are in English and go through T() (language.py, German in texts_de.py).
"""

__version__ = "2.12.1"      # MAJOR.MINOR.PATCH; build_portable.py puts it into the manuals

import atexit
import contextlib
import ctypes
import gc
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
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox
from types import SimpleNamespace

import pymupdf

import updater
import worker
import engine
import readers
import widgets as ui
import language
import modules
import windrop
from worker import Worker
from settings_view import SettingsView, accuracy_choice
from language import T, Tn, percentage
from preview import Preview, reading_text, ocr_words_of, words_text  # noqa: F401 (the tests also use reading_text and ocr_words_of)

SETTINGS_FILE = engine.HERE / "settings.json"     # next to the .exe (portable); up to version 2.6 einstellungen.json (_from_german)
FIRST_START = engine.HERE / "first_start.json"             # from the installer: chosen language, modules still to be downloaded
LEVELS = ("fast", "normal", "best")              # accuracy; "best" also reads with PaddleOCR (engine: paddle)
DEFAULTS = {"suffix": "_OCR", "accuracy": "best", "auto_rotate": True, "open_folder": True,
            "fraktur": "auto", "formulas": True,                  # recognize formulas (only with "best", PP-FormulaNet)
            "vl": True,                                      # handwriting with a model of its own (Qwen or GLM-OCR)
            "script": True,                                  # old German handwriting (Kurrent Transcriber)
            "auto_save": True,                               # save the result right next to the original
            "last_open_dir": "", "last_export_dir": "",
            "geometry": "", "scale": 0.0, "maximized": False,  # window: position in pixels, scaling of the screen at that time
            "list_width": 300,                             # file list (points)
            "view": {"zoom": "width", "words": True, "text": False},       # document view (preview.py)
            "language": "auto",                               # "auto": like Windows, otherwise "de" or "en"
            "to_download": [],                                 # modules whose download continues at the next start
            "offered": "",                                   # what is newer for a module and has been pointed out once (names, separated by spaces)
            "dark": None}                                    # None: theme as set in Windows


def read_json(path):
    """Content as a dict; empty if the file is missing, damaged or was edited by hand"""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _with_defaults(defaults, values):
    """Put saved values over the defaults; unknown ones and values of another type (edited by hand, another version) are dropped"""
    def fits(k, v):
        if k == "zoom":
            return v in ("width", "window", "page") or type(v) is int and 10 <= v <= 1000
        return v in (None, True, False) if defaults[k] is None else type(v) is type(defaults[k])
    return {k: values[k] if k in values and fits(k, values[k]) else v for k, v in defaults.items()}


# einstellungen.json, the settings up to version 2.6: old key -> (key, values where they have changed)
GERMAN_SETTINGS = {"genauigkeit": ("accuracy", {"schnell": "fast", "maximal": "best"}), "fraktur": ("fraktur", {"immer": "always", "aus": "off"}),
                   "formeln": ("formulas", {}), "skala": ("scale", {}), "maximiert": ("maximized", {}), "listenbreite": ("list_width", {}),
                   "ansicht": ("view", {}), "zoom": ("zoom", {"breite": "width", "fenster": "window", "seite": "page"}), "woerter": ("words", {}),
                   "sprache": ("language", {}), "nachladen": ("to_download", {})}


def _from_german(old):
    """Settings from einstellungen.json with the keys and values of today"""
    s = {}
    for k, v in old.items():
        key, changed = GERMAN_SETTINGS.get(k, (k, {}))
        s[key] = _from_german(v) if isinstance(v, dict) else changed.get(v, v) if isinstance(v, str) else \
            [modules.OLD_NAMES.get(n, n) for n in v if isinstance(n, str)] if isinstance(v, list) else v
    if "accuracy" not in s and ("fast" in s or "folien" in s):              # from before version 2.0
        s["accuracy"] = "fast" if s.get("fast") else "best" if s.get("folien", True) else "normal"
    return s


def load_settings():
    old = read_json(SETTINGS_FILE) or _from_german(read_json(SETTINGS_FILE.with_name("einstellungen.json")))
    s = _with_defaults(DEFAULTS, old)
    s["view"] = _with_defaults(DEFAULTS["view"], s["view"])
    first = read_json(FIRST_START)
    s.update({k: v for k, v in first.items() if k in ("language", "to_download")})
    if first:
        save_settings(s)
        FIRST_START.unlink(missing_ok=True)
    return s


def save_settings(s):
    try:
        new = SETTINGS_FILE.with_suffix(".new")         # first complete, then in place: a crash in between does not cost the settings
        new.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(new, SETTINGS_FILE)
        SETTINGS_FILE.with_name("einstellungen.json").unlink(missing_ok=True)
    except OSError:
        pass                                            # write-protected stick, for example


def on_screen(geometry):
    """Saved window size and position ("1060x680+120+80") for this start: if the window was on a screen that is no
    longer connected, it would stay invisible; then only use the size. "" if the value is invalid."""
    m = re.fullmatch(r"(\d+x\d+)(?:\+(-?\d+)\+(-?\d+))?", geometry or "")
    if not m:
        return ""
    if m.group(2) is None:
        return geometry
    try:
        import ctypes
        metrics = ctypes.windll.user32.GetSystemMetrics                # area of all screens together
        left, top, width, height = metrics(76), metrics(77), metrics(78), metrics(79)
    except (AttributeError, OSError):
        return m.group(1)
    x, y = int(m.group(2)), int(m.group(3))
    visible = left - 100 <= x <= left + width - 100 and top <= y <= top + height - 100   # title bar within reach
    return geometry if visible else m.group(1)


def remove_stale_workdirs(days=7):
    """Remove temporary folders left behind by a program that crashed or was killed, after a week
    (a program that ends normally cleans up its own folder). One that has been open for that long keeps its folder: it holds IN_USE open."""
    cutoff = time.time() - days * 86400
    for d in Path(tempfile.gettempdir()).glob("pdf-ocr-*"):
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                (d / IN_USE).unlink(missing_ok=True)       # Windows refuses while the other program is running
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


IN_USE = "in_use"


@contextlib.contextmanager
def awake():
    """Windows does not go to sleep while this runs (a long recognition, a download); the screen may still turn off. Counts for the calling thread."""
    state = ctypes.windll.kernel32.SetThreadExecutionState
    state(0x80000001)                                       # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    try:
        yield
    finally:
        state(0x80000000)


def copy_over(source, target):
    """Copy a file to target, which may exist: it is only replaced when the copy is complete (a full disk would otherwise destroy it)"""
    part = target.with_name(target.name + ".part")
    try:
        shutil.copyfile(source, part)
        os.replace(part, target)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def clear_away(folder, seconds=15):
    """Delete a temporary folder; processes that have just ended sometimes hold on to their files for a moment"""
    end = time.time() + seconds
    while folder.exists():
        shutil.rmtree(folder, ignore_errors=True)
        if time.time() > end:
            break
        time.sleep(0.1)


def count_pages(path):
    try:
        with pymupdf.open(path) as doc:
            return len(doc)
    except Exception:
        return 0


def unreadable(path):
    """Why this file cannot be read at all, in one plain sentence; "" if nothing speaks against it"""
    try:
        with open(path, "rb"):
            pass
        with pymupdf.open(path) as doc:
            return "" if doc.is_pdf and (doc.needs_pass or len(doc)) else T("The file is damaged or not a PDF.")
    except FileNotFoundError:
        return T("The file no longer exists.")
    except OSError as e:
        return T("No access to the file: {reason}", reason=e.strerror or e)
    except Exception:                                               # noqa: BLE001 – MuPDF knows many ways to reject a file
        return T("The file is damaged or not a PDF.")


def has_text(path):
    try:
        with pymupdf.open(path) as doc:
            return any(page.get_text("words") for page in doc)
    except Exception:
        return False


def result_stem(stem, suffix):
    """Name of the result without extension: <name><suffix>. If the name already ends with the suffix (an earlier result that was
    recognized again with "Add anyway"), it stays; the free name is then "Name_OCR (2).pdf" instead of
    "Name_OCR_OCR.pdf"."""
    return stem if suffix and stem.endswith(suffix) else stem + suffix


def save_next_to_original(result, src, suffix):
    """Copy the result into the folder of the original, as <name><suffix>.pdf. An existing file is never
    overwritten: then "Name_OCR (2).pdf", "Name_OCR (3).pdf", … (like unique()). Returns the target path;
    OSError if the folder is not writable or the like (a half-written file is removed)."""
    src = Path(src)
    target = src.with_name(result_stem(src.stem, suffix) + ".pdf")
    for _ in range(1000):
        cand = unique([target], existing=True)[0]
        try:
            with open(result, "rb") as f, open(cand, "xb") as g:     # "x": never overwrite, not even by a hair
                try:
                    shutil.copyfileobj(f, g)
                except BaseException:
                    g.close()
                    cand.unlink(missing_ok=True)
                    raise
            return cand
        except FileExistsError:                       # has only just been created: take the next name
            continue
    raise OSError(T("No free file name for {name}", name=target.name))


def unexported_text(n):
    return Tn(n, "One result has not been exported yet and will be lost.",
              "{n} results have not been exported yet and will be lost.")


def natural_key(path):
    """Sorted as in Explorer/Finder: "Chapter 2" before "Chapter 10"."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(path))]


def files_text(n):
    return Tn(n, "{n} file", "{n} files")


def fmt_duration(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec} s"
    if sec < 3600:
        return f"{sec // 60} min {sec % 60:02d} s"
    return f"{sec // 3600} h {sec % 3600 // 60:02d} min"


WAITING, RUNNING, DONE, FAILED, CANCELLED = "waiting", "running", "done", "error", "canceled"
STATUS_TEXT = {WAITING: "waiting", FAILED: "Error", CANCELLED: "canceled"}
STATUS_ICON = {WAITING: "wait", RUNNING: "run", DONE: "done", FAILED: "fail", CANCELLED: "cancel"}
# What is noticeable about a finished result (item["note"])
ALREADY_SEARCHABLE, NO_TEXT, WARNING = "searchable", "empty", "warning"
MODULE_NAMES = {"paddleocr": "PaddleOCR", "formulas": "Formula recognition", "vl": "Handwriting recognition", "hw": "GLM-OCR",
                "kurrent": "Old German handwriting"}        # modules in the status bar and in notices
RING_MS = 350                   # the progress ring follows a newly reported state for this long
DETAILS_HEIGHT = 200             # height of the opened details (points)


class ActivityList(tk.Canvas):
    """What the pages are doing right now (in the details): one line per page with a small bar (how far the page is) and
    the activity; pages waiting for a reader service are grey. Without running pages, a sentence that explains it."""

    def __init__(self, parent, bg, width):
        super().__init__(parent, width=width, height=1, highlightthickness=0, bd=0, bg=bg)
        self.active = []
        self.bind("<Configure>", lambda e: self._draw())

    def show(self, active):
        self.active = list(active)
        self._draw()

    def _draw(self):
        self.delete("all")
        w, h, P = self.winfo_width(), self.winfo_height(), ui.px
        if w < 40:
            return
        fnt, row = ui.font(12), P(20)
        if not self.active:
            self.create_text(0, P(2), anchor="nw", font=fnt, fill=ui.TEXT3, width=w - P(4),
                             text=T("While files are being read, this shows what each page is doing."))
            return
        space = max(1, h // row)
        visible = self.active if len(self.active) <= space else self.active[:space - 1]
        column, bw, bh = ui.text_width(T("Page {page}", page=888), fnt) + P(8), P(46), P(3)
        for k, a in enumerate(visible):
            cy, waiting = k * row + row // 2, a.where == "waiting"
            self.create_text(0, cy, anchor="w", text=T("Page {page}", page=a.page), font=fnt, fill=ui.TEXT)
            self.create_rectangle(column, cy - bh // 2, column + bw, cy + bh - bh // 2, fill=ui.TRACK, outline="")
            if round(bw * a.share):
                self.create_rectangle(column, cy - bh // 2, column + round(bw * a.share), cy + bh - bh // 2,
                                      fill=ui.blend(ui.TRACK, ui.ACCENT, 0.45) if waiting else ui.ACCENT, outline="")
            x = column + bw + P(10)
            self.create_text(x, cy, anchor="w", text=ui.shorten(a.text, fnt, w - x - P(4)), font=fnt,
                             fill=ui.TEXT3 if waiting else ui.TEXT2)
        if len(visible) < len(self.active):
            rest = len(self.active) - len(visible)
            self.create_text(0, len(visible) * row + row // 2, anchor="w", font=fnt, fill=ui.TEXT3,
                             text=Tn(rest, "… and {n} more page", "… and {n} more pages"))


class App(tk.Tk):
    COLLECT_EVERY = 3000               # ms between two runs of the garbage collection (_collect_garbage)
    SIZE, SMALLEST = (1180, 760), (920, 560)               # window at the first start and smallest one (points)
    LIST_WIDTH = (220, 640)                                          # width of the file list: at least, at most
    version = __version__

    def __init__(self):
        ui.dpi_aware()
        super().__init__()
        self.withdraw()                                         # only show it when everything is built
        gc.disable()
        self._collect_garbage()
        self.settings = load_settings()
        language.choose_language(self.settings["language"])
        dark = self.settings.get("dark")
        ui.set_theme(ui.system_dark() if dark is None else dark)      # without an own choice: like Windows
        self.title("PDF-OCR")
        self._place_window()
        self.items = {}                 # iid -> dict(src, rel, pages, status, result, words, secs, exported, …)
        remove_stale_workdirs()
        self.workdir = Path(tempfile.mkdtemp(prefix="pdf-ocr-"))
        self.in_use = open(self.workdir / IN_USE, "w", encoding="ascii")       # noqa: SIM115 – open until the end, see remove_stale_workdirs
        atexit.register(lambda: (self.in_use.close(), clear_away(self.workdir)))
        (self.workdir / "tmp").mkdir()
        self.running = False
        self.progress_text, self.activity, self.activity_name = "", [], ""   # for the status bar and the details
        self.cancel_event = threading.Event()
        self.msgs = queue.Queue()
        self.process = Worker(self.workdir / "tmp")                # the process that recognizes
        self.counter, self.uncounted = 0, []       # uncounted: files whose pages still have to be counted
        self.var_rotate = tk.BooleanVar(value=self.settings["auto_rotate"])
        self.var_open = tk.BooleanVar(value=self.settings["open_folder"])
        self._check_modules()
        g = self.settings["accuracy"]
        self.var_accuracy = tk.StringVar(value="best" if g not in LEVELS else g)
        if g == "best" and not self.paddle_ok:
            self.var_accuracy.set("normal")
        self.var_formulas = tk.BooleanVar(value=bool(self.settings.get("formulas", True)) and self.formulas_ok)
        self.var_vl = tk.BooleanVar(value=bool(self.settings.get("vl", True)) and self.vl_ok)
        self.var_script = tk.BooleanVar(value=bool(self.settings.get("script", True)) and self.script_ok)
        # Missing modules: switch (on: is being downloaded), text below it, order, thread of the current one
        self.var_module = {n: tk.BooleanVar(value=False) for n in modules.NAMES}
        self.module_text, self.module_queue, self.module_active, self.module_share = {}, [], None, 0.0
        self.module_cancelled, self.module_thread = threading.Event(), None
        self.module_sizes, self.module_leaving = {}, None          # space in use, as far as counted; module that is being deleted
        # New version. kind: "" (not looked for), searching, latest, error, there, downloading or ready (downloaded); text: error or how far the download is
        self.new_version = SimpleNamespace(kind="", found=None, text="", share=0.0, setup=None, cancelled=threading.Event())
        self.var_vl.trace_add("write", lambda *a: self._refresh_levels())
        if modules.REMOVED.is_dir():                            # not completely deleted last time
            threading.Thread(target=modules.clean_up, daemon=True).start()
        fr = self.settings.get("fraktur")
        self.var_fraktur = tk.StringVar(value=fr if fr in ("auto", "always", "off") else "auto")
        self.var_suffix = tk.StringVar(value=self.settings["suffix"])
        self.var_auto_save = tk.BooleanVar(value=bool(self.settings["auto_save"]))
        self.var_theme = tk.StringVar(value="auto" if dark is None else "dark" if dark else "light")
        self.var_language = tk.StringVar(value=self.settings["language"] if self.settings["language"] in language.LANGUAGES else "auto")
        self.ring_shown, self.ring_target = {}, {}    # progress ring of the current file: shown / reported
        self.last_skipped = 0  # files skipped when adding the last time (see add_paths)
        self.done_text = ""           # addition to the status bar after a run ("done in 21 s")
        self.in_settings, self._show_job, self._dpi_job = False, None, None

        self._build()
        ui.titlebar(self)
        self.deiconify()
        if self.settings["maximized"]:
            self.state("zoomed")
        self.taskbar = ui.Taskbar(self)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self.drain)
        self.after(2000, self._follow_windows)
        self.bind("<Configure>", self._window_moved, add="+")
        for seq, fn in (("<Control-o>", self.add_files), ("<Control-O>", self.add_folder), ("<Control-e>", self.export), ("<Control-Return>", self.start),
                        ("<Control-comma>", self.toggle_settings), ("<Escape>", self._back), ("<Delete>", self._delete_key),
                        ("<Control-k>", lambda: self._view(self.preview.toggle_words)), ("<Control-t>", lambda: self._view(self.preview.toggle_text)),
                        ("<Control-plus>", lambda: self.preview.zoom_by(1)), ("<Control-KP_Add>", lambda: self.preview.zoom_by(1)),
                        ("<Control-minus>", lambda: self.preview.zoom_by(-1)), ("<Control-KP_Subtract>", lambda: self.preview.zoom_by(-1)),
                        ("<Control-Key-0>", lambda: self.preview.set_zoom("window"))):
            self.bind(seq, lambda e, fn=fn: fn())
        windrop.enable(self, lambda files: self.msgs.put(("drop", files)))
        problems = self.check_setup()
        if problems:
            messagebox.showerror(T("Installation incomplete"), "\n".join(problems))
        elif self.settings["to_download"]:           # wanted by the installer or interrupted when the program was closed
            self.after(500, lambda: self.download_modules(self.settings["to_download"]))
        elif self._to_offer():
            self.after(1500, self._offer_module)

    # ------------------------------------------------------------------ Window
    def _place_window(self):
        """Size and position from last time, on the screen of that time and in its scaling"""
        m = re.match(r"(\d+)x(\d+)(?:\+(-?\d+)\+(-?\d+))?", on_screen(self.settings.get("geometry")))
        place = (int(m[3]), int(m[4])) if m and m[3] else None
        left, top, right, bottom = ui.work_area(*(place or (0, 0)))
        ui.init(self, place or (0, 0))
        f = ui.S / (self.settings["scale"] or ui.S)
        w, h = (round(int(m[1]) * f), round(int(m[2]) * f)) if m else map(ui.px, self.SIZE)
        w, h = min(w, right - left), min(h, bottom - top - ui.px(40))
        x, y = place or ((left + right - w) // 2, (top + bottom - h - ui.px(40)) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(*map(ui.px, self.SMALLEST))
        self._normal = self.geometry()              # last one when the window was not maximized
        self._points = w / ui.S, h / ui.S           # its size, independent of the screen

    def _window_moved(self, e):
        if e.widget is self:
            if ui.Menu.current:
                ui.Menu.current.close()
            ui.cancel_later(self, self._dpi_job)
            self._dpi_job = ui.later(self, 200, self._check_screen)

    def _check_screen(self):
        """If the window is now on a screen with another scaling, rebuild it in that size, but only when the mouse lets go of it"""
        self._dpi_job = None
        if ctypes.windll.user32.GetAsyncKeyState(1) & 0x8000:
            self._dpi_job = ui.later(self, 150, self._check_screen)
            return
        if ui.rescale(self):
            self.minsize(*map(ui.px, self.SMALLEST))
            if self.state() == "normal":
                self.geometry("x".join(str(ui.px(p)) for p in self._points))
            self._rebuild(ui.IS_DARK)
        elif self.state() == "normal":
            self._normal, now = self.geometry(), (self.winfo_width() / ui.S, self.winfo_height() / ui.S)
            if max(abs(a - b) for a, b in zip(now, self._points)) > 12:       # if it is smaller, it is only the different border of the new screen
                self._points = now

    # ------------------------------------------------------------------ Construction
    def _label(self, parent, text="", size=14, color=None, bold=False, **kw):
        return tk.Label(parent, text=text, font=ui.font(size, bold), fg=color or ui.TEXT, bg=parent.cget("bg"), **kw)

    def _build(self):
        """The command bar at the top, the status bar at the bottom, and between them one of three pages: files and document, the invitation to
        add files, or the settings (show_page)"""
        self._build_bar()
        self._build_foot()
        self.middle = tk.Frame(self, bg=ui.BG)
        self.middle.pack(fill="both", expand=True)
        self._build_workspace()
        self._build_invitation()
        self.sett = SettingsView(self.middle, self)
        self.notice = ui.Notice(self.middle, self.middle, bg=ui.BG)      # "… is already in the list · Add anyway"
        self.update_buttons()

    def _build_bar(self):
        P = ui.px
        self.head = tk.Frame(self, bg=ui.BG)
        self.head.pack(fill="x")
        self.bar = tk.Frame(self.head, bg=ui.BG)
        left, right = tk.Frame(self.bar, bg=ui.BG), tk.Frame(self.bar, bg=ui.BG)
        right.pack(side="right")
        left.pack(side="left")

        def button(where, text, command, tip, gap=2, **kw):
            b = ui.Button(where, text, command, **{"kind": "flat", **kw})
            b.pack(side="left", padx=P(gap))
            ui.Tip(b, tip)
            return b
        self.add_btn = button(left, T("Add"), self.show_add_menu, T("Add PDF files or a whole folder"), icon_name="plus", arrow=True)
        self.start_btn = button(left, T("Recognize"), self.start, lambda: T("Stop recognition") if self.running else T("Start text recognition (Ctrl+Enter)"),
                               kind="accent", icon_name="play", gap=6, min_width=128)
        self.export_btn = button(left, T("Export"), self.export, T("Save the results wherever you like (Ctrl+E)"), icon_name="export")
        self.remove_btn = button(left, T("Remove"), self.remove_selected, T("Take the selected files off the list (Del). The files themselves stay "
                                                                               "where they are."),
                                icon_name="delete")
        self.accuracy_box = ui.Dropdown(right, accuracy_choice(self), self.var_accuracy, command=self.accuracy_chosen, prefix=T("Accuracy") + ": ", kind="flat")
        self.accuracy_box.pack(side="left", padx=P(2))
        self.sett_btn = button(right, T("Settings"), self.toggle_settings, T("Settings (Ctrl+comma)"), icon_name="gear")
        self.sett_head = tk.Frame(self.head, bg=ui.BG)
        b = ui.Button(self.sett_head, "", self.toggle_settings, kind="flat", icon_name="back")
        b.pack(side="left")
        ui.Tip(b, T("Back (Esc)"))
        self._label(self.sett_head, T("Settings"), bold=True).pack(side="left", padx=P(8))
        ui.separator(self).pack(fill="x")

    def _build_foot(self):
        P = ui.px
        self.foot = foot = tk.Frame(self, bg=ui.BG)
        foot.pack(side="bottom", fill="x")
        ui.separator(foot).pack(fill="x")
        row = tk.Frame(foot, bg=ui.BG)
        row.pack(fill="x", padx=(P(14), P(6)), pady=P(3))
        self.log_btn = ui.Button(row, T("Details"), self.toggle_log, kind="flat", size=12, tall=26)
        self.log_btn.pack(side="right")                         # pack it first so that a long status does not push it out
        ui.Tip(self.log_btn, T("Log and work in progress"))
        self.download_btn = ui.Button(row, "", lambda: self.show_setting("modules" if self.module_active or self.module_leaving else "info"), kind="flat", size=12, tall=26)
        ui.Tip(self.download_btn, lambda: T("Go to the modules in the settings") if self.module_active or self.module_leaving else T("Go to the update in the settings"))
        self.progress = ui.Progress(row)
        self.progress.pack(side="right", padx=P(12))
        self.progress.show(False)                               # only visible during recognition
        self.status = self._label(row, size=12, color=ui.TEXT2, anchor="w")
        self.status.pack(side="left", fill="x", expand=True)
        # Details: on the left what the pages are doing right now, above it "Graphics card is reading" while it calculates, on the right the log
        self.details = tk.Frame(self, bg=ui.BG, height=P(DETAILS_HEIGHT))
        self.details.pack_propagate(False)
        ui.separator(self.details).pack(fill="x")
        left = tk.Frame(self.details, bg=ui.BG, width=P(420))
        left.pack_propagate(False)
        left.pack(side="left", fill="y", padx=P(14), pady=P(8))
        head = tk.Frame(left, bg=ui.BG)
        head.pack(fill="x", pady=(0, P(4)))
        self._label(head, T("In progress"), 12, bold=True).pack(side="left")
        self.gpu_lbl = self._label(head, T("Graphics card is reading"), 12, ui.ACCENT_TEXT)        # only while it calculates
        self.activity_list = ActivityList(left, bg=ui.BG, width=P(410))
        self.activity_list.pack(fill="both", expand=True)
        ui.separator(self.details, vertical=True).pack(side="left", fill="y")
        right = tk.Frame(self.details, bg=ui.BG)
        right.pack(side="left", fill="both", expand=True, padx=(P(14), 0), pady=P(8))
        self._label(right, T("Log"), 12, bold=True, anchor="w").pack(fill="x", pady=(0, P(4)))
        self.text = tk.Text(right, wrap="word", font=ui.font(12), relief="flat", spacing1=P(1), bd=0, bg=ui.BG, fg=ui.TEXT2, highlightthickness=0,
                            width=1, height=1, insertbackground=ui.TEXT, selectbackground=ui.ACCENT, selectforeground=ui.ON_ACCENT, state="disabled")
        bar = ui.ScrollBar(right, self.text.yview)
        self.text.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("head", foreground=ui.TEXT, font=ui.font(12, bold=True), spacing1=P(6))
        self.text.tag_configure("quiet", foreground=ui.TEXT3)
        self.text.tag_configure("good", foreground=ui.GREEN)
        self.text.tag_configure("note", foreground=ui.ORANGE)
        self.text.tag_configure("error", foreground=ui.RED)
        self._draw_details()
        self._show_download()
        # read-only, but text can be selected and copied (a disabled text field would not get the focus otherwise)
        self.text.bind("<Button-1>", lambda e: self.text.focus_set(), add="+")
        self.text.bind("<Control-a>", lambda e: (self.text.tag_add("sel", "1.0", "end-1c"), "break")[1])

    def _build_workspace(self):
        """The files on the left, the document on the right; the border between them can be dragged"""
        P = ui.px
        self.workspace = space = tk.Frame(self.middle, bg=ui.BG)
        self.left = tk.Frame(space, bg=ui.BG, width=P(self.settings["list_width"]))
        self.left.pack_propagate(False)
        self.left.pack(side="left", fill="y")
        self.file_list = ui.RowList(self.left, self._selection_changed)
        self.file_list.pack(fill="both", expand=True, pady=P(4))
        handle = tk.Frame(space, bg=ui.BG, cursor="sb_h_double_arrow")
        ui.separator(handle, vertical=True).pack(side="left", fill="y", padx=(P(2), 0))
        handle.pack(side="left", fill="y")
        for w in (handle, *handle.winfo_children()):
            w.bind("<B1-Motion>", self._drag_border)
        self.preview = Preview(space, self.settings["view"], self.open_result)
        self.preview.pack(side="left", fill="both", expand=True)
        self.file_list.c.bind("<Double-1>", lambda e: self.open_result())
        self.file_list.c.bind("<ButtonRelease-3>", self.context_menu)       # on release, as in Windows

        space.bind("<Configure>", lambda e: self._list_width())

    def _drag_border(self, e):
        self.settings["list_width"] = round((e.x_root - self.workspace.winfo_rootx()) / ui.S)
        self._list_width()

    def _list_width(self):
        """Chosen width of the list, at most so much that enough space is left for the document"""
        at_least, at_most = self.LIST_WIDTH
        self.settings["list_width"] = max(at_least, min(at_most, self.settings["list_width"]))
        self.left.configure(width=ui.px(max(at_least, min(self.settings["list_width"], self.workspace.winfo_width() / ui.S - 580))))

    def _build_invitation(self):
        """Without files: where to drag them, and two buttons to choose some"""
        P = ui.px
        self.invitation = tk.Frame(self.middle, bg=ui.BG)
        middle = tk.Frame(self.invitation, bg=ui.BG)
        middle.place(relx=0.5, rely=0.46, anchor="center")
        tk.Label(middle, image=ui.icon("doc", P(56), ui.TEXT3), bg=ui.BG).pack()
        tk.Label(middle, text=T("Drop PDF files here"), font=ui.font(20, title=True), fg=ui.TEXT, bg=ui.BG).pack(pady=(P(16), P(4)))
        self._label(middle, T("PDF-OCR makes them searchable. The original stays unchanged."), color=ui.TEXT2).pack()
        buttons = tk.Frame(middle, bg=ui.BG)
        buttons.pack(pady=(P(24), 0))
        ui.Button(buttons, T("Choose files"), self.add_files, kind="accent").pack(side="left", padx=P(4))
        ui.Button(buttons, T("Choose a folder"), self.add_folder).pack(side="left", padx=P(4))

    def show_page(self):
        """Bring the right page to the middle"""
        page = self.sett if self.in_settings else self.workspace if self.items else self.invitation
        for s in (self.sett, self.workspace, self.invitation):
            if s is not page and s.winfo_manager():
                s.pack_forget()
        if not page.winfo_manager():
            page.pack(fill="both", expand=True)
        head, away = (self.sett_head, self.bar) if self.in_settings else (self.bar, self.sett_head)
        away.pack_forget()
        if not head.winfo_manager():
            head.pack(fill="x", padx=ui.px(8), pady=ui.px(8))

    def toggle_settings(self):
        """Open the settings or go back to the files"""
        self.in_settings = not self.in_settings
        self.notice.hide()
        self.show_page()
        if not self.in_settings:
            self.store_settings()

    def show_setting(self, section):
        if not self.in_settings:
            self.toggle_settings()
        self.sett.show(section)

    def _back(self):
        if self.in_settings:
            self.toggle_settings()
        else:
            self.notice.hide()

    def _delete_key(self):
        """Del takes the chosen files off the list, but not while a text is being edited"""
        if not self.in_settings and not isinstance(self.focus_get(), (tk.Entry, tk.Text)):
            self.remove_selected()

    def _view(self, command):
        if not self.in_settings and self.preview.is_result:
            command()

    # ------------------------------------------------------------------ Download missing modules
    def _check_modules(self):
        """Which modules are there (…_ok), which can be downloaded (missing)?"""
        self.paddle_ok, self.paddle_why = readers.available()
        self.formulas_ok = self.paddle_ok and readers.formulas_available()
        self.glm_formulas = self.paddle_ok and readers.hw_folder() is not None     # GLM-OCR also reads the formulas: the module for them is not needed
        qwen = self.paddle_ok and readers.vl_available() and readers.qwen() is not None
        glm = self.paddle_ok and readers.hw_folder() is not None
        self.writer = "Qwen" if qwen else "GLM-OCR" if glm else ""        # who reads handwriting: on the graphics card or on the processor
        self.vl_ok = bool(self.writer)
        self.script_ok = self.paddle_ok and readers.old_script_folder() is not None
        there = {"paddleocr": self.paddle_ok, "formulas": self.formulas_ok, "vl": qwen, "hw": glm, "kurrent": self.script_ok}
        nvidia = readers.has_nvidia()
        self.missing = [n for n in modules.NAMES if not there[n] and modules.downloadable(n) and (nvidia or n != "vl")]
        self.nvidia = nvidia                                    # GLM-OCR is then only for formulas: offered under "Modules", not under "Recognition"
        # Something newer for an installed module. Next to Qwen none of it is needed: it reads the handwriting, and the NVIDIA card the lines of PaddleOCR
        self.outdated = [n for n in ("paddleocr", "hw") if not qwen and there[n] and modules.outdated(n)]

    def download_state(self, name):
        """Line below the setting for a missing module: what turning it on does, or how far the download is"""
        if name in self.module_queue:
            shown = self.module_text.get(name, T("waiting …"))
            return T("PaddleOCR {progress}", progress=shown) if name == "paddleocr" else shown
        rest, total = modules.missing_bytes(name), modules.download_size(name)
        new, further = ((T("“Best” first downloads PaddleOCR ({amount})"), T("“Best” resumes the PaddleOCR download ({amount} left)")) if name == "paddleocr"
                       else (T("not installed, switching on downloads {amount}"), T("not installed, switching on resumes the download ({amount} left)")))
        text = T(new, amount=modules.amount(total)) if rest >= total else T(further, amount=modules.amount(rest))
        return f"{self.module_text[name]}\n{text}" if name in self.module_text else text       # before it the reason why it did not work

    def accuracy_chosen(self):
        """"Best" downloads PaddleOCR if it is still missing; another choice cancels the download"""
        if "paddleocr" in self.missing:
            if self.var_accuracy.get() == "best":
                self.download_modules(["paddleocr"])
            else:
                self.cancel_modules("paddleocr")
        self.sett.show_extras()

    def _refresh_levels(self):
        """Explanation of "Best" in both dropdowns: it names the handwriting model if one reads along"""
        for box in (self.accuracy_box, self.sett.rows["paddleocr"][0]):
            box.options = accuracy_choice(self)

    def module_state(self, name):
        """(state of a module in words, what its button does; empty: nothing right now)"""
        if name in self.module_queue:
            return self.module_text.get(name, T("waiting …")), T("Cancel")
        if name in self.missing:
            return self.download_state(name) if name in self.module_text else T("not installed, {amount} download", amount=modules.amount(modules.missing_bytes(name))), T("Download")
        if self.module_leaving:
            return T("removing …") if name == self.module_leaving or name in modules.dependents(self.module_leaving) else T("installed"), ""
        if name in self.outdated:
            new = T("installed, faster version available ({amount})") if name == "paddleocr" else T("installed, better model available ({amount})")
            text = T(new, amount=modules.amount(modules.missing_bytes(name)))
            return f"{self.module_text[name]}\n{text}" if name in self.module_text else text, T("Update now")
        g = self.module_sizes.get(name)
        text = T("installed, uses {amount}", amount=modules.amount(g)) if g else T("installed")
        if name == "formulas" and self.glm_formulas:
            text += " · " + T("not needed, GLM-OCR reads the formulas")
        if name in ("hw", "kurrent"):
            text += " · " + (T("runs on the graphics unit") if (readers.hw_device() if name == "hw" else readers.OldScriptService.device()) else T("runs on the processor"))
        if name == "paddleocr" and self.writer != "Qwen" and readers.onnx():
            text += " · " + (T("runs on the graphics unit") if readers.onnx()[1] == "dml" else T("runs on the processor"))
        return text, T("Remove")

    def module_button(self, name):
        if name in self.module_queue:
            self.cancel_modules(name)
        elif name in self.missing or name in self.outdated:
            self.download_modules([name])
        else:
            self.remove_module(name)

    def _to_offer(self):
        """Module with something newer that has not been pointed out yet, or None"""
        return next((n for n in self.outdated if modules.newest(n) not in self.settings["offered"].split()), None)

    def _offer_module(self):
        """Point out once that there is something newer for a module; later it is only in the settings"""
        if self.notice.visible:                                 # "PDF-OCR is now version …", for example: after that
            self.after(1000, self._offer_module)
            return
        name = self._to_offer()
        if name is None:
            return
        self.settings["offered"] = f"{self.settings['offered']} {modules.newest(name)}".strip()
        self.store_settings()
        text = T("PaddleOCR can now read several times faster ({amount}).") if name == "paddleocr" else T("There is a better model for handwriting ({amount}).")
        self.notice.show(T(text, amount=modules.amount(modules.missing_bytes(name))), duration=None, actions=[(T("Update now"), lambda: self.download_modules([name]))])

    def remove_module(self, name):
        """Delete after asking, together with the modules that need it. For the program it is gone immediately, the space is freed in the background."""
        if self._busy():
            self.notice.show(T("This works once no recognition, download or removal is running."), duration=6000)
            return
        affected = [name, *modules.dependents(name)]
        space = sum(self.module_sizes.get(n, 0) for n in affected)
        question = T("Remove {module}?", module=T(MODULE_NAMES[name]))
        if len(affected) > 1:
            question += "\n\n" + T("These modules need it and are removed too: {modules}.", modules=", ".join(T(MODULE_NAMES[n]) for n in affected[1:]))
        if space:
            question += "\n\n" + T("This frees {amount}.", amount=modules.amount(space))
        to_download = sum(modules.download_size(n) for n in affected)
        if to_download:
            question += " " + T("You can download it again at any time ({amount}).", amount=modules.amount(to_download))
        if not messagebox.askyesno(T("Remove module?"), question, icon="warning", default="no"):
            return
        self.module_leaving = name

        def work():
            try:
                modules.remove(name)
            except modules.Failure as e:
                self.msgs.put(("module_gone", name, str(e)))
                return
            self.msgs.put(("module_gone", name, ""))
            modules.clean_up()
            self.msgs.put(("module_deleted", name, space))
        threading.Thread(target=work, daemon=True).start()
        self._show_download()
        for n in modules.NAMES:
            self.sett.write_module(n)

    def _module_removed(self, name, reason):
        """The module has been put aside (reason ""), it is still being deleted; or it did not work"""
        if reason:
            self.module_leaving = None
            self._show_download()
            for n in modules.NAMES:
                self.sett.write_module(n)
            self.notice.show(T("{module} could not be removed: {reason}", module=T(MODULE_NAMES[name]), reason=reason), duration=None)
            return
        self.module_sizes.clear()
        self._check_modules()
        if not self.paddle_ok and self.var_accuracy.get() == "best":
            self.var_accuracy.set("normal")
        for var, there in ((self.var_formulas, self.formulas_ok), (self.var_vl, self.vl_ok), (self.var_script, self.script_ok)):
            if not there:
                var.set(False)
        ui.crossfade(self, lambda: self._rebuild(ui.IS_DARK))

    def module_switched(self, name):
        if self.var_module[name].get():
            self.download_modules([name])
        else:
            self.cancel_modules(name)

    def download_modules(self, names):
        """Download modules and what they need (PaddleOCR first), one after the other in the background"""
        for n in modules.NAMES:
            if n not in self.module_queue and (n in self.missing and (n in names or any(n in modules.NEEDS[m] for m in names)) or n in self.outdated and n in names):
                self.module_queue.append(n)
                self.module_text.pop(n, None)
                self.var_module[n].set(True)
                if n == "paddleocr":
                    self.var_accuracy.set("best")
                self._write_module(n)
        self._next_module()

    def cancel_modules(self, name):
        """Do not download name any more, nor anything that needs it; what has been downloaded stays for the next time"""
        for n in [n for n in self.module_queue if n == name or name in modules.NEEDS[n]]:
            self.module_queue.remove(n)
            self.module_text.pop(n, None)
            self.var_module[n].set(False)
            if n == "paddleocr" and self.var_accuracy.get() == "best":
                self.var_accuracy.set("normal")
            if n == self.module_active:
                self.module_cancelled.set()
            self._write_module(n)

    def _next_module(self):
        if self.module_active or not self.module_queue:
            return
        self.module_active = name = self.module_queue[0]
        self.module_cancelled = cancelled = threading.Event()
        last = [0.0, ""]

        def notify(text, share):
            kind = re.sub(r"[\d.,]+", "", text)              # numbers at most five times per second, new steps immediately
            if kind != last[1] or time.monotonic() - last[0] > 0.2:
                last[:] = time.monotonic(), kind
                self.msgs.put(("module", name, text, share))

        def work():
            try:
                with awake():
                    modules.download(name, notify, cancelled.is_set)
                reason = ""
            except modules.Cancelled:
                reason = None
            except modules.Failure as e:
                reason = str(e)
            except Exception as e:                          # otherwise the switch would stay on forever here
                self.log(traceback.format_exc())
                reason = T("Unexpected error: {error}", error=e)
            self.msgs.put(("module_end", name, reason))
        self.module_thread, self.module_share = threading.Thread(target=work, daemon=True), 0.0
        self.module_thread.start()
        self._show_download()

    def _module_done(self, name, reason):
        """A module is there (reason ""), did not work (reason) or was cancelled (None)"""
        self.module_active = None
        if reason is not None:
            waiting = [n for n in self.module_queue if n == name or (reason and name in modules.NEEDS[n])]
            for n in waiting:
                self.module_queue.remove(n)
                self.module_text.pop(n, None)
                self.var_module[n].set(False)
                if n == "paddleocr" and reason:
                    self.var_accuracy.set("normal")
            if reason:
                self.module_text[name] = reason
                for n in waiting:
                    self._write_module(n)
                if not self.in_settings:               # the reason is already shown there
                    self.notice.show(T("{module} could not be downloaded: {reason}", module=T(MODULE_NAMES[name]), reason=reason), duration=None,
                                       actions=[(T("Settings"), lambda: self.show_setting("modules" if name in self.outdated else "recognition"))])
            else:                                           # there: the switch for downloading becomes the real one
                self.module_sizes.clear()
                formulas_before, updated = self.formulas_ok, name in self.outdated
                self._check_modules()
                if not updated:                                 # otherwise the switches stay as they are
                    if name == "formulas" or name == "hw" and (self.writer == "Qwen" or not formulas_before):      # next to Qwen, GLM-OCR only reads formulas
                        self.var_formulas.set(True)
                    if name == "vl" or name == "hw" and self.writer == "GLM-OCR":      # (for "paddleocr" the choice is already "Best")
                        self.var_vl.set(True)
                    if name == "kurrent":
                        self.var_script.set(True)
                self.store_settings()
                self.notice.show(T("{module} is downloaded and will be used from now on.", module=T(MODULE_NAMES[name])))
                ui.crossfade(self, lambda: self._rebuild(ui.IS_DARK))
        self._next_module()
        self._show_download()

    # ------------------------------------------------------------------ New version
    @staticmethod
    def can_update():
        return updater.installed()

    def _update_is(self, kind, **values):
        """New state; shows it in the settings and, while downloading, in the status bar"""
        u = self.new_version
        u.kind, u.text = kind, values.pop("text", "")
        u.__dict__.update(values)
        self.sett.write_update()
        self._show_download()
        if kind == "ready":
            if self.in_settings and self.sett.section == "info" and not self._busy():
                self.install_update()
            else:                                               # busy with something else by now: do not just close
                self.notice.show(T("Version {version} is downloaded. Installing it closes PDF-OCR briefly.", version=u.found.version), duration=None,
                                   actions=[(T("Install"), self.install_update)])

    def find_update(self):
        self._update_is("searching")

        def work():
            try:
                found = updater.find_newer(__version__)
                self.msgs.put(("update", "available" if found else "latest", dict(found=found)))
            except modules.Failure as e:
                self.msgs.put(("update", "error", dict(text=str(e))))
        threading.Thread(target=work, daemon=True).start()

    def download_update(self):
        found, cancelled = self.new_version.found, threading.Event()
        self._update_is("downloading", cancelled=cancelled, share=0.0)
        last = [0.0]

        def notify(text, share):
            if time.monotonic() - last[0] > 0.1 or share >= 1:
                last[0] = time.monotonic()
                self.msgs.put(("update_progress", text, share))

        def work():
            try:
                self.msgs.put(("update", "ready", dict(setup=updater.download(found, notify, cancelled.is_set))))
            except modules.Cancelled:
                pass
            except (modules.Failure, OSError) as e:
                self.msgs.put(("update", "available", dict(text=str(e))))
        threading.Thread(target=work, daemon=True).start()

    def cancel_update(self):
        self.new_version.cancelled.set()
        self._update_is("available")

    def install_update(self):
        """Start the downloaded installer and make room for it"""
        if self._busy():
            self.notice.show(T("This works once no recognition, download or removal is running."), duration=6000)
        elif self._may_close():
            try:
                updater.launch(self.new_version.setup)
            except OSError as e:                                # prevented by antivirus software, for example
                self._update_is("available", text=T("The installer could not be started: {reason}", reason=e))
                return
            self._close()

    def after_update(self):
        """The first start after the update"""
        threading.Thread(target=clear_away, args=(updater.folder(), 60), daemon=True).start()        # the installer is only just ending
        self.notice.show(T("PDF-OCR is now version {version}.", version=__version__), duration=12000)

    def _busy(self):
        return bool(self.running or self.module_queue or self.module_leaving)

    @staticmethod
    def check_setup():
        problems = []
        if not engine.TESSERACT.exists():
            problems.append(T("Tesseract not found: {path}", path=engine.TESSERACT))
        if not (engine.TESSDATA / f"{engine.LANG}.traineddata").exists():
            problems.append(T("Language file missing: {path}", path=engine.TESSDATA / (engine.LANG + ".traineddata")))
        if not engine.GLYPHLESS_TTF.exists():
            problems.append(T("File missing: {path}", path=engine.GLYPHLESS_TTF))
        if not engine.lexicon.main_list().is_file():
            problems.append(T("Word list missing: {path}", path=engine.lexicon.main_list()))
        return problems

    # ------------------------------------------------------------------ File list
    def show_add_menu(self):
        if not self.running and not ui.Menu.just_closed(self.add_btn):
            ui.Menu(self.add_btn, [dict(text=T("Files …"), symbol="doc", shortcut=T("Ctrl+O"), command=self.add_files),
                                    dict(text=T("Folder …"), symbol="folder", shortcut=T("Ctrl+Shift+O"), command=self.add_folder)]).below(self.add_btn)

    def add_paths(self, paths, base=None, _skipped=None):
        """Add PDF files and whole folders (with subfolders) to the list; returns the number of new rows.
        Skipped are earlier results (the name ends with the suffix) and files that are already in the list;
        a notice with "Add anyway" then appears at the bottom of the list
        (self.last_skipped: how many it was this time)."""
        top = _skipped is None
        skipped = [] if top else _skipped
        known = {str(it["src"]).lower() for it in self.items.values()}
        added = 0
        for p in paths:
            p = Path(p)
            if p.is_dir():
                added += self.add_paths(sorted(p.rglob("*.pdf"), key=natural_key), base=p,
                                        _skipped=skipped)
                known = {str(it["src"]).lower() for it in self.items.values()}
                continue
            if p.suffix.lower() != ".pdf" or not p.is_file():
                continue
            if p.stem.endswith(self.var_suffix.get() or "\0"):
                skipped.append((p, base, "result"))
            elif str(p).lower() in known:
                skipped.append((p, base, "duplicate"))
            else:
                self._new_row(p, base)
                known.add(str(p).lower())
                added += 1
        if top:
            if added:
                self._count_pages()
                self.after(50, self.process.start)           # start it now, then it begins immediately after the click
            if added and not self.running:
                self.reset_progress()
            if added and self.in_settings:
                self.toggle_settings()
            self.update_buttons()
            self.last_skipped = len(skipped)
            if skipped:
                self._report_skipped(skipped)
        return added

    def _new_row(self, p, base=None):
        """Create a row for the PDF file p (base: folder its name is shown relative to); returns the iid."""
        rel = p.relative_to(base) if base else Path(p.name)
        self.counter += 1
        iid = f"f{self.counter}"
        self.uncounted.append(iid)
        self.items[iid] = dict(src=p, rel=rel, pages=None, status=WAITING, result=None, words=0,
                               secs=0, exported=False, saved=None, save_failed=False, error="", detail="")
        self.set_item(iid)
        if not self.file_list.selection():
            self.file_list.select([iid])
            self.file_list.c.focus_set()                            # can be used with the arrow keys right away
        return iid

    def _count_pages(self, ms=150):
        """Count the pages of the new files, at most ms at a time: with a folder full of large PDFs the list is there immediately, and the
        numbers fill in"""
        end = time.perf_counter() + ms / 1000
        while self.uncounted and time.perf_counter() < end:
            iid = self.uncounted.pop(0)
            if iid in self.items:
                self.set_item(iid, pages=count_pages(self.items[iid]["src"]))
        if not self.running:
            self._show_totals()
        if self.uncounted:
            ui.later(self, 1, lambda: self._count_pages(30))

    def _report_skipped(self, skipped):
        """Notice at the bottom of the list: what was skipped and why, with "Add anyway"."""
        suffix = self.var_suffix.get()
        reasons = {g for _, _, g in skipped}
        n = len(skipped)
        if n == 1:                          # the notice itself puts in "{name}" (shortened if there is not enough space)
            text = (T("Skipped “{name}”: ends in “{suffix}” like a result", name="{name}", suffix=suffix) if "result" in reasons
                    else T("“{name}” is already in the list"))
        else:
            text = Tn(n, "", "Skipped {n} files: they end in “{suffix}” like results" if reasons == {"result"} else
                      "{n} files are already in the list" if reasons == {"duplicate"} else
                      "Skipped {n} files: earlier results or already in the list", suffix=suffix)
        self.notice.show(text, name=skipped[0][0].name if n == 1 else "",
                           actions=[(T("Add anyway"), lambda: self._add_anyway(skipped))])

    def _add_anyway(self, skipped):
        """"Add anyway": add the skipped files after all, a duplicate as a row of its own. Their result
        overwrites nothing; next to the original it is then called "Name_OCR (2).pdf", for example."""
        if self.running:
            self.bell()
            return
        new = [self._new_row(p, base) for p, base, _ in skipped if p.is_file()]
        if new:
            self._count_pages()
            self.reset_progress()
            self.file_list.select(new)
            self.file_list.show(new[-1])
        self.update_buttons()

    def reset_progress(self):
        self.progress.set(0)
        self.progress.show(False)
        self.done_text = ""

    def on_drop(self, paths):
        if self.running:
            self.bell()
            return
        if not self.add_paths(paths) and not self.last_skipped:
            self.notice.show(T("No PDF files found"), duration=4000)

    def add_files(self):
        if self.running:
            return
        files = filedialog.askopenfilenames(title=T("Add PDF files"), filetypes=[("PDF", "*.pdf")],
                                            initialdir=self.settings.get("last_open_dir") or None)
        if files:
            self.settings["last_open_dir"] = str(Path(files[0]).parent)
            self.add_paths(files)

    def add_folder(self):
        if self.running:
            return
        folder = filedialog.askdirectory(title=T("Add a folder of PDF files"),
                                         initialdir=self.settings.get("last_open_dir") or None)
        if folder:
            self.settings["last_open_dir"] = folder
            if not self.add_paths([folder]) and not self.last_skipped:
                self.notice.show(T("No PDF files in “{name}”"), name=Path(folder).name or folder, duration=5000)

    def remove_selected(self):
        if self.running:
            return
        away = self.file_list.selection()
        unexported = [i for i in away if self.items[i]["status"] == DONE and not self.items[i]["exported"]]
        if unexported and not messagebox.askyesno(T("Remove from the list?"), unexported_text(len(unexported)) + " " + T("Remove anyway?")):
            return
        if away:
            rest = [i for i in self.file_list.order if i not in away]
            next_one = next((i for i in rest if self.file_list.order.index(i) > self.file_list.order.index(away[0])), rest[-1] if rest else None)
            for iid in away:
                self.items.pop(iid, None)
            self.file_list.remove(*away)
            if next_one:                                        # choose the next file so that one can keep pressing Del
                self.file_list.select([next_one])
        self.update_buttons()

    def clear_list(self):
        if self.running or not self.items:
            return
        unexported = [it for it in self.items.values() if it["status"] == DONE and not it["exported"]]
        if unexported and not messagebox.askyesno(T("Remove all?"), unexported_text(len(unexported))
                                                  + " " + T("Remove anyway?")):
            return
        self.items.clear()
        self.file_list.remove(*self.file_list.order)
        self.reset_progress()
        self.update_buttons()

    def set_item(self, iid, **fields):
        it = self.items.get(iid)
        if not it:
            return
        it.update(fields)
        status = it["status"]
        self.file_list.set_row(iid, title=str(it["rel"]), text=self.status_text(it), color=ui.RED if status == FAILED else None)
        if status == RUNNING:
            self._ring(iid, it.get("frac", 0.0))
        else:
            ui.stop(self, ("ring", iid))
            self.ring_shown.pop(iid, None)
            self.ring_target.pop(iid, None)
            self.file_list.set_row(iid, symbol=ui.icon(STATUS_ICON[status], ui.px(18)))
        if "status" in fields and iid == self.preview.key:          # the original becomes the result (or the other way round)
            self._show_chosen()

    def _ring(self, iid, target):
        """Progress ring of the current file: follows the reported share softly (RING_MS), never backwards."""
        shown = self.ring_shown.get(iid)
        if shown is None or target <= shown or not self.file_list.winfo_ismapped():
            ui.stop(self, ("ring", iid))
            self.ring_target[iid] = target
            self._show_ring(iid, target)
        elif target != self.ring_target.get(iid):
            self.ring_target[iid] = target
            ui.animate(self, ("ring", iid), shown, target, RING_MS, lambda f: self._show_ring(iid, f))
        else:                               # same target (other fields new, rebuilt): make sure the image is set
            self._show_ring(iid, shown)

    def _show_ring(self, iid, share):
        self.ring_shown[iid] = share
        self.file_list.set_row(iid, symbol=ui.icon("run", ui.px(18), fraction=share))

    def status_text(self, it):
        """Second line of a file in the list. The icon before it already says whether it is finished; here is what else there is to know."""
        status = it["status"]
        if status == RUNNING:
            return it.get("detail", "")
        if status == FAILED:
            return it.get("error") or T(STATUS_TEXT[FAILED])
        texts = [Tn(it["pages"], "{n} page", "{n} pages")] if it["pages"] else []
        if status == DONE:
            words = Tn(it["words"], "{n} word", "{n} words")
            texts.append({ALREADY_SEARCHABLE: T("was already searchable"), NO_TEXT: T("no text found"),
                          WARNING: T("{words}, please see details", words=words)}.get(it.get("note"), words))
            if it.get("save_failed") and not it["exported"]:
                texts.append(T("not saved, please export"))
            elif it.get("saved") and re.search(r" \(\d+\)\.pdf$", it["saved"].name):      # only if the name differs from the usual one
                texts.append(T("saved as {name}", name=it["saved"].name))
            elif not it["exported"]:
                texts.append(T("not saved yet"))
        elif status == CANCELLED or self.running:
            texts.append(T(STATUS_TEXT[status]))
        return " · ".join(texts)

    def _selection_changed(self):
        self.update_buttons()
        ui.cancel_later(self, self._show_job)                   # when going through quickly, only the file one stays at
        self._show_job = ui.later(self, 60, self._show_chosen)

    def _show_chosen(self):
        """Show the chosen file on the right: the result if there is one, otherwise the original"""
        self._show_job = None
        iid = self._chosen()
        it = self.items.get(iid)
        if not it:
            self.preview.show_empty(T("Select a file to view it."))
            return
        done = bool(it["status"] == DONE and it["result"] and Path(it["result"]).exists())
        pdf = Path(it["result"] if done else it["src"])
        if (self.preview.key, self.preview.pdf, self.preview.is_result) != (iid, pdf, done):
            self.preview.show(iid, pdf, is_result=done, total=it["words"])

    def _chosen(self):
        """The file that the document view and opening refer to: the one of the selection clicked last, otherwise the first chosen one"""
        choice = self.file_list.selection()
        return self.file_list.active if self.file_list.active in choice else choice[0] if choice else None

    def update_buttons(self):
        busy = self.running
        self.add_btn.config(state="disabled" if busy else "normal")
        self.remove_btn.config(state="normal" if self.file_list.selection() and not busy else "disabled")
        has_done = any(it["status"] == DONE for it in self.items.values())
        self.export_btn.config(state="normal" if has_done and not busy else "disabled")
        if not busy:
            self.start_btn.config(text=T("Recognize"), kind="accent", icon_name="play", command=self.start,
                                  state="normal" if self.items else "disabled")
        else:
            self.start_btn.config(text=T("Cancel"), kind="normal", icon_name="stop", command=self.cancel,
                                  state="disabled" if self.cancel_event.is_set() else "normal")
        if not busy:
            self._show_totals()
        self.show_page()

    def _show_totals(self):
        """Status bar without a running recognition: how many files and pages, and after a run how long it took"""
        n, pages = len(self.items), sum(it["pages"] or 0 for it in self.items.values())
        self.status.config(text=" · ".join(x for x in (files_text(n), Tn(pages, "{n} page", "{n} pages"), self.done_text) if x) if n else "")

    def open_result(self, iid=None):
        """Open the result in the PDF program"""
        it = self.items.get(iid or self._chosen())
        if it and it["status"] == DONE and it["result"] and it["result"].exists():
            try:
                os.startfile(it["saved"] if it.get("saved") and it["saved"].exists() else it["result"])
            except OSError as e:
                messagebox.showerror(T("Preview"), T("The file could not be opened:") + f"\n{e}")

    def context_menu(self, event):
        iid = self.file_list.row_at(event.y)
        if not iid:
            return
        if iid not in self.file_list.selection():
            self.file_list.select([iid], active=iid)
        it = self.items[iid]
        done, free = it["status"] == DONE, not self.running
        entries = [dict(text=T("Open result"), symbol="extern", command=lambda: self.open_result(iid), active=done),
                     dict(text=T("Show original in Explorer"), symbol="folder", command=lambda: self._in_explorer(it["src"]))]
        if done and it.get("saved"):
            entries.append(dict(text=T("Show the result in Explorer"), symbol="folder", command=lambda: self._in_explorer(it["saved"])))
        entries += [None, dict(text=T("Export …"), symbol="export", shortcut=T("Ctrl+E"), command=self.export, active=done and free),
                      dict(text=T("Remove"), symbol="delete", shortcut=T("Del"), command=self.remove_selected, active=free),
                      dict(text=T("Remove all"), command=self.clear_list, active=free)]
        ui.Menu(self.file_list.c, entries).at(event.x_root, event.y_root)

    def toggle_log(self):
        """Open and close the details"""
        if self.details.winfo_manager():
            self.details.pack_forget()
        else:
            self.details.pack(side="bottom", fill="x", after=self.foot)
            self.update_idletasks()
            self.text.see("end")
        self.log_btn.config(on=bool(self.details.winfo_manager()))

    # ------------------------------------------------------------------ Light / dark, language, screen
    def set_theme_choice(self):
        """Theme chosen (like Windows, light, dark): remember it and rebuild if this changes the look."""
        self.settings["dark"] = {"light": False, "dark": True}.get(self.var_theme.get())   # like Windows: None
        self.store_settings()
        self.apply_theme(ui.system_dark() if self.settings["dark"] is None else self.settings["dark"])

    def set_language(self):
        """Language chosen: remember it and rebuild the window in it"""
        self.settings["language"] = self.var_language.get()
        self.store_settings()
        before = language.active_language()
        language.choose_language(self.settings["language"])
        if language.active_language() != before:
            self.done_text = ""
            ui.crossfade(self, lambda: self._rebuild(ui.IS_DARK))

    def apply_theme(self, dark):
        """Change the theme behind an image of the old window, which then fades out softly (ui.crossfade), instead of
        visibly taking everything down and building it up."""
        dark = bool(dark)
        if dark != ui.IS_DARK:
            ui.crossfade(self, lambda: self._rebuild(dark))

    def _rebuild(self, dark):
        """Swap the palette and rebuild the user interface. List, document, progress, log, notice and a running recognition
        are kept (the worker thread does not touch any widgets)."""
        if ui.Menu.current:
            ui.Menu.current.close()
        log, details, bar_state = self.text.get("1.0", "end-1c"), bool(self.details.winfo_manager()), (self.progress.value, self.progress.maximum)
        shows, status, notice, section = self.progress.visible and self.running, self.status.cget("text"), self.notice.snapshot(), self.sett.section
        choice, active, top, position = self.file_list.selection(), self.file_list.active, self.file_list.top / ui.px(ui.RowList.ROW), self.preview.position()
        ui.set_theme(dark)
        self.configure(bg=ui.BG)
        for w in self.winfo_children():
            if not getattr(w, "stays", False):        # cover sheet of the crossfade
                w.destroy()
        self._build()                                  # (also draws "In progress" again)
        self.sett.show(section)
        for row in log.splitlines(keepends=True):
            self._log_add(row)
        if details:
            self.toggle_log()
        self.progress.set(*bar_state, at_once=True)
        self.progress.show(shows)
        for iid in self.items:
            self.set_item(iid)
        self.file_list.select(choice, active=active)
        self.update_buttons()
        if self.running:
            self.status.config(text=status)
        self.update_idletasks()
        self.file_list._scroll(top * ui.px(ui.RowList.ROW))
        ui.cancel_later(self, self._show_job)
        self._show_chosen()
        self.preview._arrange(position)
        if notice:
            self.notice.show(*notice, at_once=True)
        ui.later(self, 200, lambda: ui.titlebar(self))  # recolour the title bar in the middle of the crossfade, not before

    # ------------------------------------------------------------------ Process
    def log(self, msg):
        self.msgs.put(("log", msg))

    @staticmethod
    def _log_kind(msg):
        """Look of a log line: file name bold, pages and computing times quiet, notes orange, errors red."""
        s = msg.lstrip()
        if not msg.startswith(" "):
            return ("head",)
        for kind, starts in (("error", ("✘",)), ("note", ("ACHTUNG", "WARNING", "Hinweis", "Note", "!")), ("good", ("✔",)),
                            ("quiet", ("Seite ", "Page ", "Rechenzeit", "Computing time", "PaddleOCR nicht nötig", "PaddleOCR not needed",
                                       "Gespeichert", "Saved"))):
            if s.startswith(starts):
                return (kind,)
        return ()

    def _log_add(self, msg, index="end", tags=None):
        """Append text to the (read-only) log in the details."""
        self.text.config(state="normal")
        self.text.insert(index, msg, self._log_kind(msg) if tags is None else tags)
        self.text.config(state="disabled")

    def drain(self):
        while not self.msgs.empty():
            kind, *val = self.msgs.get()
            if kind == "log":
                self._log_add(val[0])
                self.text.see("end")
            elif kind == "active":
                self.show_activity(*val)
            elif kind == "drop":
                self.on_drop(val[0])
            elif kind == "item":
                self.set_item(val[0], **val[1])
            elif kind == "module":
                if val[0] in self.module_queue:            # (no longer if it has just been cancelled)
                    self.module_text[val[0]], self.module_share = val[1:]
                    self._write_module(val[0])
                    self._show_download()
            elif kind == "module_end":
                self._module_done(*val)
            elif kind == "module_size":
                self.module_sizes[val[0]] = val[1]
                self.sett.write_module(val[0])
            elif kind == "module_gone":
                self._module_removed(*val)
            elif kind == "module_deleted":
                self.module_leaving = None
                self._show_download()
                self.notice.show(T("{module} is removed, {amount} are free again.", module=T(MODULE_NAMES[val[0]]), amount=modules.amount(val[1])) if val[1]
                                   else T("{module} is removed.", module=T(MODULE_NAMES[val[0]])))
            elif kind == "update":
                self._update_is(val[0], **val[1])
            elif kind == "update_progress":
                if self.new_version.kind == "downloading":              # (no longer if it has just been cancelled)
                    self.new_version.text, self.new_version.share = val
                    self.sett.update_lbl.config(text=T("{progress} downloaded", progress=val[0]))
                    self._show_download()
            elif kind == "progress":
                done, total, eta = val
                self.progress.set(done, max(total, 1))
                self.taskbar.show(done / max(total, 1))
                self.progress_text = Tn(total, "{percent} of {n} page", "{percent} of {n} pages", percent=percentage(done / max(total, 1)))
                if eta:
                    self.progress_text += " · " + T("about {time} left", time=fmt_duration(eta))
                self.update_status()
            elif kind == "done":
                self.running, self.done_text = False, val[0]
                self.progress.show(False, delayed=900)     # let it stand full first, then hide it
                self.taskbar.show(None)
                self.taskbar.flash()
                for iid in self.items:                          # without "waiting"
                    self.set_item(iid)
                self.update_buttons()
                self.bell()
                if val[1]:
                    self._report_done(val[1])
        self.after(100, self.drain)

    def _write_module(self, name):
        self.sett.write_state(name)

    def _show_download(self):
        """In the status bar: which module is being downloaded or deleted, otherwise the update"""
        if self.module_active or self.module_leaving or self.new_version.kind == "downloading":
            self.download_btn.config(text=T("Downloading {name} · {percent}", name=T(MODULE_NAMES[self.module_active]), percent=percentage(self.module_share)) if self.module_active
                                 else T("Removing {name} …", name=T(MODULE_NAMES[self.module_leaving])) if self.module_leaving
                                 else T("Downloading {name} · {percent}", name=T("Update"), percent=percentage(self.new_version.share)))
            if not self.download_btn.winfo_manager():
                self.download_btn.pack(side="right", after=self.log_btn)
        else:
            self.download_btn.pack_forget()

    def _report_done(self, r):
        """Summary of a run as a notice instead of a dialog one would have to click away: with "Open folder" or "Export".
        Errors and anything not saved stay until the notice is closed; otherwise it disappears after a while."""
        if r["failed"]:
            text = T("{ok} of {n} read", ok=r["ok"], n=r["n"]) + " · " + T("{files} with errors", files=files_text(r["failed"]))
            actions, duration = [(T("Details"), self._show_details)], None
        elif r["unsaved"]:
            text = T("{files} not saved next to the original, please export", files=files_text(len(r["unsaved"])))
            actions, duration = [(T("Export"), self.export)], None
        elif r["saved_files"]:
            text = Tn(r["ok"], "{n} file recognized and saved next to the original", "{n} files recognized and saved next to the originals")
            actions, duration = [(T("Open folder"), lambda: self._in_explorer(r["saved_files"][0]))], 12000
        else:
            text = Tn(r["ok"], "{n} file recognized", "{n} files recognized")
            actions, duration = [(T("Export"), self.export)], 12000
        self.notice.show(text, actions=actions, duration=duration)

    def _show_details(self):
        if not self.details.winfo_manager():
            self.toggle_log()

    @staticmethod
    def _in_explorer(path):
        subprocess.Popen(["explorer", "/select,", str(path)])

    def show_activity(self, name, active):
        """What is being worked on, for the details ("In progress", "Graphics card is reading"). active: [engine.Activity, …]; empty: nothing"""
        self.activity, self.activity_name = list(active), name
        self._draw_details()

    def _draw_details(self):
        """Draw the details from self.activity (also after changing the theme)."""
        self.activity_list.show(self.activity)
        gpu = any(a.where == "gpu" for a in self.activity)
        if gpu and not self.gpu_lbl.winfo_manager():
            self.gpu_lbl.pack(side="right")
        elif not gpu and self.gpu_lbl.winfo_manager():
            self.gpu_lbl.pack_forget()

    def update_status(self):
        if self.running:
            self.status.config(text=self.progress_text)

    def cancel(self):
        self.cancel_event.set()
        self.process.cancel()
        self.start_btn.config(state="disabled")
        self.progress_text = T("Stopping …")
        self.activity = []
        self.status.config(text=self.progress_text)

    def start(self):
        if self.running:
            return
        todo = [iid for iid, it in self.items.items() if it["status"] != DONE]
        if not todo:
            if self.items and messagebox.askyesno(T("Read again?"), T("All files are already done. Read them again?")):
                todo = list(self.items)
            if not todo:
                return
        problems = self.check_setup()
        if problems:
            messagebox.showerror(T("Installation incomplete"), "\n".join(problems))
            return
        if self.in_settings:
            self.toggle_settings()
        self.store_settings()
        self.notice.hide()
        self._count_pages(10 ** 7)                            # the progress counts all pages
        self.cancel_event.clear()
        self.process.begin()
        self.running = True
        for iid in todo:
            self.set_item(iid, status=WAITING, error="", detail="", exported=False, saved=None, save_failed=False)
        self.progress.set(0, 1)
        self.progress.show(True)
        self.update_buttons()
        accuracy = self.var_accuracy.get()
        opts = dict(fast=accuracy == "fast", auto_rotate=bool(self.var_rotate.get()),
                    paddle=accuracy == "best" and self.paddle_ok, fraktur=self.var_fraktur.get(),
                    formulas=bool(self.var_formulas.get()), vl=bool(self.var_vl.get()), script=bool(self.var_script.get()))
        if accuracy == "best" and not self.paddle_ok:
            self.notice.show(T("PaddleOCR is not downloaded yet, so this time accuracy “Normal” is used."), duration=None)
        save = (self.var_suffix.get() or "_OCR") if self.var_auto_save.get() else None
        threading.Thread(target=self.worker, args=(todo, opts, save), daemon=True).start()

    def _collect_garbage(self):
        """Python's garbage collection only runs here, in the thread of the window. By itself it would run in whichever thread is creating
        something; if it cleans up old Tk variables in a worker thread (after changing the theme, for example), it asks the thread of the
        window for it, and if that one is waiting for the worker thread (start of the recognition, a shared lock), the
        program hangs (seen in the window test on 2026-12-23). Costs about 12 ms."""
        gc.collect()
        self.after(self.COLLECT_EVERY, self._collect_garbage)

    def _follow_windows(self):
        """If Windows has changed between light and dark or its accent colour in the meantime, the window follows"""
        dark = ui.system_dark() if self.settings["dark"] is None else ui.IS_DARK
        if (dark, ui.accent()) != (ui.IS_DARK, ui.ACCENT) and not ui.Menu.current:
            ui.crossfade(self, lambda: self._rebuild(dark))
        self.after(2000, self._follow_windows)

    def worker(self, todo, opts, save=None):
        """Recognition in the background. save: suffix for saving automatically next to the original (None: off)."""
        with awake():
            self._read_all(todo, opts, save)

    def _read_all(self, todo, opts, save):
        total = sum(self.items[i]["pages"] or 1 for i in todo)
        done_before, ok, failed = 0, 0, 0
        unsaved, saved_files = [], []
        t0 = time.perf_counter()
        self.msgs.put(("progress", 0, total, None))
        for iid in todo:
            it = self.items[iid]
            n = it["pages"] or 1
            if self.cancel_event.is_set():
                self.msgs.put(("item", iid, dict(status=CANCELLED, detail="")))
                continue
            dst = self.workdir / f"{iid}.pdf"
            self.log(f"{it['rel']}  ({Tn(n, "{n} page", "{n} pages")})\n")
            self.msgs.put(("item", iid, dict(status=RUNNING, frac=0.0, detail=T("Reading · {percent}", percent=percentage(0)))))
            t_file = time.perf_counter()

            def progress(page, pages, base=done_before, iid=iid):
                # page: finished pages of this file including fractions of the ones in progress (reported continuously)
                done = base + page
                elapsed = time.perf_counter() - t0
                eta = elapsed / done * (total - done) if done > 0.05 * total or (done and elapsed > 20) else None
                self.msgs.put(("progress", done, total, eta))
                frac = page / max(pages, 1)
                self.msgs.put(("item", iid, dict(frac=frac, detail=T("Reading · {percent}", percent=percentage(frac)))))

            handwriting = set()             # pages on which the handwriting model has read

            def activity(active, name=str(it["rel"]), handwriting=handwriting):
                handwriting.update(a.page for a in active if a.text.startswith(T("reading handwriting")))
                self.msgs.put(("active", name, active))

            try:
                warnings = []

                def file_log(msg, warnings=warnings):
                    if "ACHTUNG" in msg or "WARNING" in msg:
                        warnings.append(msg)
                    self.log(msg)
                if reason := unreadable(it["src"]):
                    raise engine.OcrError(reason)
                pages, words = self.process.read(it["src"], dst, log=file_log, progress=progress, activity=activity, **opts)
                secs = time.perf_counter() - t_file
                note = ""
                if not words:
                    note = ALREADY_SEARCHABLE if has_text(dst) else NO_TEXT
                if warnings:                    # the old text layer could not be removed, for example
                    note = WARNING
                saved, save_error = None, ""
                if save is not None:            # save next to the original; if that fails, there is still "Export"
                    try:
                        saved = save_next_to_original(dst, it["src"], save)
                    except OSError as e:
                        save_error = e.strerror or str(e)
                self.msgs.put(("item", iid, dict(status=DONE, detail="", result=dst, words=words, secs=secs,
                                                 pages=pages, note=note, exported=saved is not None, saved=saved,
                                                 save_failed=bool(save_error))))
                if handwriting:
                    self.log("  " + Tn(len(handwriting), "Read with {model}: page {pages}", "Read with {model}: pages {pages}", model=self.writer,
                                       pages=", ".join(map(str, sorted(handwriting)))) + "\n")
                text = {ALREADY_SEARCHABLE: T("Already searchable"), NO_TEXT: T("No text found")}.get(note)
                self.log("  " + (T("✔ {text} ({time})", text=text, time=fmt_duration(secs)) if text else
                                 T("✔ {words} recognized ({time})", words=words_text(words), time=fmt_duration(secs))) + "\n")
                if saved is not None:
                    saved_files.append(saved)
                    self.log("  " + T("Saved next to the original: {path}", path=saved) + "\n")
                elif save_error:
                    unsaved.append(str(it["rel"]))
                    self.log("  " + T("! Could not be saved next to the original ({reason}). Use “Export” to save it elsewhere.", reason=save_error) + "\n")
                ok += 1
            except engine.OcrError as e:
                cancelled = self.cancel_event.is_set()
                self.msgs.put(("item", iid, dict(status=CANCELLED if cancelled else FAILED, detail="",
                                                 error="" if cancelled else str(e))))
                self.log(f"  ✘ {e}\n")
                failed += 0 if cancelled else 1
            except Exception as e:                       # unexpected: details into the log
                self.msgs.put(("item", iid, dict(status=FAILED, detail="", error=str(e))))
                self.log("  " + T("✘ Error: {error}", error=e) + f"\n{getattr(e, "trace", '') or traceback.format_exc()}\n")
                failed += 1
            done_before += n
            self.msgs.put(("active", "", []))
            self.msgs.put(("progress", done_before, total, None))
        self.process.end_run()
        elapsed = fmt_duration(time.perf_counter() - t0)
        if self.cancel_event.is_set():
            self.msgs.put(("done", T("canceled"), None))
            return
        summary = dict(ok=ok, n=len(todo), failed=failed, unsaved=unsaved, saved_files=saved_files)           # for the notice (_report_done)
        self.msgs.put(("done", T("finished in {time}", time=elapsed), summary))

    # ------------------------------------------------------------------ Export
    def export(self):
        if self.running:
            return
        sel = [i for i in self.file_list.selection() if self.items[i]["status"] == DONE]
        chosen = sel or [i for i, it in self.items.items() if it["status"] == DONE]
        if not chosen:
            return
        suffix = self.var_suffix.get()
        initial = self.settings.get("last_export_dir") or None
        if len(chosen) == 1:
            it = self.items[chosen[0]]
            target = filedialog.asksaveasfilename(
                title=T("Save OCR PDF as"), defaultextension=".pdf", initialdir=initial,
                initialfile=result_stem(it["rel"].stem, suffix) + ".pdf", filetypes=[("PDF", "*.pdf")])
            if not target:
                return
            targets = [(chosen[0], Path(target))]       # the dialog already asks about overwriting
            folder = Path(target).parent
        else:
            folder = filedialog.askdirectory(title=T("Choose a folder for {n} OCR PDFs", n=len(chosen)), initialdir=initial)
            if not folder:
                return
            folder = Path(folder)
            names = unique(folder / self.items[i]["rel"].with_name(result_stem(self.items[i]["rel"].stem, suffix)
                                                                     + ".pdf")
                              for i in chosen)     # files with the same name from different folders
            targets = list(zip(chosen, names))
            existing = [str(t) for _, t in targets if t.exists()]
            if existing and not messagebox.askyesno(
                    T("Overwrite files?"),
                    T("{files} already exist there, e.g.\n{path}\n\nOverwrite?", files=files_text(len(existing)), path=existing[0])):
                return
        try:
            for iid, target in targets:
                target.parent.mkdir(parents=True, exist_ok=True)
                copy_over(self.items[iid]["result"], target)
                self.set_item(iid, exported=True)
                self.log(T("Exported: {path}", path=target) + "\n")
        except OSError as e:
            messagebox.showerror(T("Export failed"), str(e))
            return
        self.settings["last_export_dir"] = str(folder)
        self.store_settings()
        if self.var_open.get():
            self._open_folder(folder)
        self.notice.show(T("{files} saved in “{folder}”", files=files_text(len(targets)), folder="{name}"), name=folder.name or str(folder),
                           actions=[] if self.var_open.get() else [(T("Open folder"), lambda: self._open_folder(folder))])

    @staticmethod
    def _open_folder(folder):
        try:
            os.startfile(folder)
        except OSError:
            pass

    # ------------------------------------------------------------------ Quit
    def store_settings(self):
        accuracy = self.var_accuracy.get()
        if self.paddle_ok or accuracy != "normal" or self.settings["accuracy"] != "best":      # keep "Best" as long as only PaddleOCR is missing
            self.settings["accuracy"] = accuracy
        self.settings.update(to_download=list(self.module_queue), auto_rotate=bool(self.var_rotate.get()),
                             open_folder=bool(self.var_open.get()), suffix=self.var_suffix.get() or "_OCR",
                             auto_save=bool(self.var_auto_save.get()), geometry=self._normal, scale=ui.S, maximized=self.state() == "zoomed")
        if self.formulas_ok:                 # without the module, do not overwrite the earlier choice
            self.settings["formulas"] = bool(self.var_formulas.get())
        if self.vl_ok:
            self.settings["vl"] = bool(self.var_vl.get())
        if self.script_ok:
            self.settings["script"] = bool(self.var_script.get())
        if engine.FRAKTUR_LANG:             # likewise without a Fraktur model
            self.settings["fraktur"] = self.var_fraktur.get()
        save_settings(self.settings)

    def on_close(self):
        if self._may_close():
            self._close()

    def _may_close(self):
        """Ask if something would be lost by closing"""
        if self.running and not messagebox.askyesno(T("Quit?"), T("Text recognition is still running. Quit anyway?")):
            return False
        unexported = [it for it in self.items.values() if it["status"] == DONE and not it["exported"]]
        if unexported and not messagebox.askyesno(
                T("Quit?"), unexported_text(len(unexported)) + " " + T("Quit anyway?")):
            return False
        return not self.module_active or messagebox.askyesno(
            T("Quit?"), T("“{name}” is still downloading. Quit anyway?\n\nNext time it continues where it stopped.",
                             name=T(modules.NAMES[self.module_active])))

    def _close(self):
        self.new_version.cancelled.set()
        self.store_settings()                               # also remembers what is still to be downloaded
        self.withdraw()                                     # gone immediately; the rest may take a moment
        self.cancel_event.set()
        self.module_cancelled.set()
        self.process.shut_down()
        if self.module_thread:
            self.module_thread.join(3)                        # it also ends the package installer
        self.destroy()


def unique(targets, existing=False):
    """Make duplicate target paths unique: files with the same name from different folders would otherwise get the
    same name, and the second result would overwrite the first: "Slide_OCR.pdf", "Slide_OCR (2).pdf", …
    (upper and lower case do not count, as in Windows). existing=True: files that already exist also count
    as taken (saving automatically next to the original never overwrites)."""
    seen, out = set(), []
    for z in map(Path, targets):
        cand, k = z, 2
        while str(cand).lower() in seen or (existing and cand.exists()):
            cand, k = z.with_name(f"{z.stem} ({k}){z.suffix}"), k + 1
        seen.add(str(cand).lower())
        out.append(cand)
    return out


# Without a window: switch -> (setting, value); German, English and the names from before version 2.0
SWITCHES = {"--genauigkeit=schnell": ("accuracy", "fast"), "--accuracy=fast": ("accuracy", "fast"), "--schnell": ("accuracy", "fast"),
            "--genauigkeit=normal": ("accuracy", "normal"), "--accuracy=normal": ("accuracy", "normal"),
            "--genauigkeit=maximal": ("accuracy", "best"), "--accuracy=best": ("accuracy", "best"), "--folien": ("accuracy", "best"),
            "--formeln": ("formulas", True), "--formulas": ("formulas", True),
            "--handschrift": ("vl", True), "--handwriting": ("vl", True), "--vl": ("vl", True),
            "--kurrent": ("script", True), "--old-script": ("script", True),
            "--fraktur=auto": ("fraktur", "auto"), "--fraktur=immer": ("fraktur", "always"), "--fraktur=aus": ("fraktur", "off"),
            "--fraktur=always": ("fraktur", "always"), "--fraktur=off": ("fraktur", "off"),
            "--sprache=de": ("language", "de"), "--sprache=en": ("language", "en"), "--language=de": ("language", "de"), "--language=en": ("language", "en")}
USAGE = {"de": """Aufruf: PDF-OCR.exe --batch [Schalter] ZIELORDNER datei1.pdf …
  --genauigkeit=schnell|normal|maximal   --formeln   --handschrift   --kurrent   --fraktur=auto|immer|aus   --sprache=de|en
        PDF-OCR.exe --laden paddleocr formulas hw  Module laden (Handschrift mit NVIDIA-Grafikkarte: vl statt hw)""",
          "en": """Usage: PDF-OCR.exe --batch [options] OUTPUT_FOLDER file1.pdf …
  --accuracy=fast|normal|best   --formulas   --handwriting   --old-script   --fraktur=auto|always|off   --language=de|en
       PDF-OCR.exe --download paddleocr formulas hw    download modules (handwriting with an NVIDIA graphics card: vl instead of hw)"""}


def batch(output_folder, files, accuracy="normal", fraktur="auto", formulas=False, vl=False, script=False):
    """Without a window: results and a log into output_folder. -> 0 if all files have been read"""
    output_folder = Path(output_folder)
    output_folder.mkdir(parents=True, exist_ok=True)
    ok = True
    named = [output_folder / (Path(f).stem + "_OCR.pdf") for f in files]
    targets = unique(named)
    with awake(), open(output_folder / T("pdf-ocr-log.txt"), "a", encoding="utf-8") as log, engine.ReadingSession() as session:
        for f, target, plain in zip(files, targets, named):
            log.write(f"{f}\n")
            if target != plain:
                log.write("  " + T("Note: {name} already exists in this run, result: {new}", name=plain.name, new=target.name) + "\n")
            try:
                if reason := unreadable(f):
                    raise engine.OcrError(reason)
                n, w = engine.process_pdf(f, target, log=log.write, fast=accuracy == "fast", paddle=accuracy == "best", fraktur=fraktur,
                                          formulas=formulas, vl=vl, script=script, session=session)
                log.write("  " + T("✔ {pages}, {words}", pages=Tn(n, "{n} page", "{n} pages"), words=words_text(w)) + "\n")
            except engine.OcrError as e:
                ok = False
                log.write(f"  ✘ {e}\n")
            except Exception as e:                       # unexpected: details into the log
                ok = False
                log.write("  " + T("✘ Error: {error}", error=e) + f"\n{traceback.format_exc()}\n")
    return 0 if ok else 1


def main():
    args = sys.argv[1:]
    if args[:1] == ["--worker"]:                  # started by the window: recognizes for it (worker.py)
        worker.main()
    if args[:1] in (["--batch"], ["--laden"], ["--download"], ["--hilfe"], ["--help"]):
        language.choose_language(load_settings()["language"])
        if args[0] in ("--laden", "--download"):
            sys.exit(modules.main(args[1:]))
        opts = dict(SWITCHES[a] for a in args[1:] if a in SWITCHES)
        rest = [a for a in args[1:] if a not in SWITCHES]
        language.choose_language(opts.pop("language", language.active_language()))
        if len(rest) < 2 or any(a.startswith("--") for a in rest):      # otherwise the window would open with the target folder as its input
            sys.exit(USAGE[language.active_language()])
        sys.exit(batch(rest[0], rest[1:], **opts))
    app = App()
    icon = engine.HERE / "pdf-ocr.ico"
    if icon.exists():
        try:
            app.iconbitmap(default=str(icon))
        except tk.TclError:
            pass
    dropped = [a for a in args if Path(a).exists()]
    if dropped:                       # files/folders dropped onto the .exe
        app.add_paths(dropped)
    if "--updated" in args:
        app.after_update()
    app.mainloop()


if __name__ == "__main__":
    main()
