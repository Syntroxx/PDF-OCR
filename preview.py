"""Document view in the main window: the chosen PDF to scroll through, with the recognized words if it is a result."""

import bisect
import contextlib
import math
import time
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pymupdf
from PIL import Image, ImageTk

import widgets as ui
from language import T, Tn
from readers import good_pages


def ocr_words_of(page):
    """Words of the invisible OCR text layer of a result page: [(word, Rect)] in the order of the layer.
    Only text set invisibly (render mode 3) counts, not the text of the PDF itself; words are separated at
    spaces, at text sections and where the next character stands elsewhere (no space follows a hyphen at the
    end of a line). Coordinates as in page.get_text(), without the rotation of the page."""
    out = []
    for t in page.get_texttrace():
        if t.get("type") != 3:
            continue
        word, box, last = "", None, None
        for code, _, _, r in list(t["chars"]) + [(32, 0, 0, (0, 0, 0, 0))]:
            space = chr(code).isspace()
            if word and (space or max(r[0] - last[2], last[0] - r[2], r[1] - last[3], last[1] - r[3]) > 0.3 * t["size"]):
                out.append((word, box))
                word, box = "", None
            if not space:
                word += chr(code)
                box = pymupdf.Rect(r) if box is None else box | pymupdf.Rect(r)
                last = r
    return out


def reading_text(words):
    """OCR words (order of the layer) as text: one line per line of text; a new one begins if the next
    word is clearly higher or lower, or further left again."""
    lines, line, before = [], [], None
    for w, r in words:
        middle, height = (r.y0 + r.y1) / 2, r.y1 - r.y0
        if before and (abs(middle - before[0]) > 0.5 * max(height, before[1]) or r.x0 < before[2] - 1):
            lines.append(" ".join(line))
            line = []
        line.append(w)
        before = (middle, height, r.x1)
    if line:
        lines.append(" ".join(line))
    return "\n".join(lines)


def words_text(n):
    """"no words", "1 word", "1,234 words\""""
    return Tn(n, "{n} word", "{n} words") if n else T("no words")


BLUE = "#4a90d9"                        # frame around the words: they are on white paper, so it is the same in both themes


def _bgr(color):
    return tuple(int(color[i:i + 2], 16) for i in (5, 3, 1))


def _as_bgr(pix):
    lines = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.stride)[:, :pix.width * 3]
    return cv2.cvtColor(lines.reshape(pix.height, pix.width, 3), cv2.COLOR_RGB2BGR)


def _smaller(source, pixels):
    """Bring a stretch source ((region of the page, pixels per point, [image, half the size, …])) down to at most this many pixels"""
    region, f, sizes = source
    excess = sizes[0].shape[0] * sizes[0].shape[1] / pixels
    if excess <= 1:
        return source
    return region, f, [cv2.resize(sizes[0], None, fx=excess ** -0.5, fy=excess ** -0.5, interpolation=cv2.INTER_AREA)]


class Preview(tk.Frame):
    """All pages of the chosen PDF one below the other; only what can be seen is drawn, and a little above and below it.
    For a result, "Words" puts a frame around every recognized word, and the mouse over it shows what was read. "Text" shows the recognized text
    of the page next to it, to select and copy. view: dictionary with "zoom" ("width": as wide as the window, but small pages not
    huge; "window": exactly as wide; "page": whole page; or percent), "words" and "text"; it belongs to the caller, who
    saves it. open_result(): open the result in the PDF program.

    Zooming: as long as the size changes, what is already drawn gets stretched (_stretched, a few milliseconds per frame) and painted directly onto the
    window. Only when it stands still are the pages arranged and drawn sharply again; until then the stretched image covers them."""

    GAP = 16                            # margin around the pages and gap between them (points)
    STEPS = (25, 33, 50, 67, 75, 90, 100, 125, 150, 175, 200, 250, 300, 400)              # zoom in percent
    NOTCH = 1.2                             # factor per notch of the mouse wheel
    LAZINESS = 0.05                           # how lazily the zoom follows its target (time constant in seconds)
    REST_MS = 140                           # this long after the last zoom movement, everything is drawn sharply
    WIDTH_AT_MOST = 160                 # "width" enlarges small pages to at most this many percent
    LARGE = 12e6                            # pages with more pixels (strong zoom, plans) are only drawn in their visible part
    SOURCE, SMALL = 5e6, 4e5               # largest image of a page that is kept for stretching, and that of distant pages (pixels)
    AHEAD = 8                              # this many pages before and after exist small in advance, so that none is empty when zooming out
    IN_MEMORY = 300e6                     # up to this size the PDF stays open in memory (bytes)
    TEXT_WIDTH = 320

    def __init__(self, parent, view, open_result):
        super().__init__(parent, bg=ui.BG)
        self.view, self.open_result = view, open_result
        self.key, self.pdf, self.is_result, self.total = None, None, False, 0
        self._paint_job = self._size_job = self._text_job = self._copied_job = None
        self._z = self._doc = self._buffer = self._ahead_job = None
        self._clear()
        self._build()
        self.show_empty("")

    def _clear(self):
        for job in (self._paint_job, self._text_job, self._ahead_job, self._z and self._z.job):
            ui.cancel_later(self, job)
        ui.stop(self, "scroll")
        if self._doc:
            self._doc.close()
            pymupdf.TOOLS.store_shrink(100)
        self._z = self._doc = self._cover_image = None             # _z: current zoom; _cover_image: the stretched image until everything is drawn sharply
        self.sources, self.frames = {}, {}                     # page -> images to stretch; page -> boxes of the words in points
        self._paint_job = self._text_job = self._ahead_job = self._pointer = self._wanted = self._target = self._exact = None
        self.n, self.sizes, self.top, self.f, self.page = 0, [], [], 1.0, 0
        self.places, self.images, self.parts, self.words, self.boxes = [], {}, {}, {}, {}

    def _build(self):
        P = ui.px
        self.head = head = tk.Frame(self, bg=ui.BG)
        head.pack(fill="x", padx=P(8), pady=P(6))
        for column, weight in ((0, 1), (1, 0), (2, 1)):
            head.grid_columnconfigure(column, weight=weight)
        left, middle, right = (tk.Frame(head, bg=ui.BG) for _ in range(3))
        left.grid(row=0, column=0, sticky="w")
        middle.grid(row=0, column=1)
        right.grid(row=0, column=2, sticky="e")

        def button(where, tip, command, **kw):
            b = ui.Button(where, command=command, kind="flat", **kw)
            b.pack(side="left", padx=P(1))
            ui.Tip(b, tip)
            return b
        self.back_btn = button(left, T("Previous page (left arrow)"), lambda: self.turn_page(-1), icon_name="up")
        self.next_btn = button(left, T("Next page (right arrow)"), lambda: self.turn_page(1), icon_name="down")
        self.page_lbl = tk.Label(left, font=ui.font(14), fg=ui.TEXT, bg=ui.BG)
        self.page_lbl.pack(side="left", padx=(P(6), 0))
        self.smaller_btn = button(middle, T("Zoom out (Ctrl+minus)"), lambda: self.zoom_by(-1), icon_name="minus")
        self.zoom_btn = button(middle, T("Page size"), self._zoom_menu, min_width=76)
        self.larger_btn = button(middle, T("Zoom in (Ctrl+plus)"), lambda: self.zoom_by(1), icon_name="plus")
        self.width_btn = button(middle, T("Fit to window width (Ctrl+0)"), lambda: self.set_zoom("window"), icon_name="width")
        self.words_btn = button(right, T("Outline the recognized words on the page (Ctrl+K)"), self.toggle_words, text=T("Words"),
                                 icon_name="words", on=self.view["words"])
        self.text_btn = button(right, T("Show the recognized text next to the page (Ctrl+T)"), self.toggle_text, text=T("Text"),
                              icon_name="text", on=self.view["text"])
        self.open_btn = button(right, T("Open the result in your PDF viewer (double-click in the list)"), self.open_result, icon_name="extern")
        self.rule = ui.separator(self)
        self.rule.pack(fill="x")

        self.body = tk.Frame(self, bg=ui.DOC)
        self.body.pack(fill="both", expand=True)
        self._build_text_panel()
        sheet = self.sheet = tk.Frame(self.body, bg=ui.DOC)
        sheet.pack(side="left", fill="both", expand=True)
        sheet.grid_rowconfigure(0, weight=1)
        sheet.grid_columnconfigure(0, weight=1)
        self.c = c = tk.Canvas(sheet, bg=ui.DOC, highlightthickness=0, bd=0, width=1, height=1, xscrollincrement=1, yscrollincrement=1, takefocus=1)
        c.grid(row=0, column=0, sticky="nsew")
        self.vertical_bar, self.horizontal_bar = ui.ScrollBar(sheet, self._bar_y), ui.ScrollBar(sheet, self._bar_x, across=True)
        self.vertical_bar.grid(row=0, column=1, sticky="ns")
        self.horizontal_bar.grid(row=1, column=0, sticky="ew")
        ui.fine_wheel(c)
        c.configure(yscrollcommand=self.vertical_bar.set, xscrollcommand=self.horizontal_bar.set)
        self.notice = tk.Label(sheet, font=ui.font(14), fg=ui.TEXT2, bg=ui.DOC, justify="center", wraplength=P(420))
        c.bind("<Configure>", self._resized)
        c.bind("<Expose>", lambda e: self._z and ui.later(self, 1, self._paint_zoom))
        c.bind("<Motion>", self._mouse)
        c.bind("<Leave>", lambda e: self._show_word(None))
        c.bind("<Button-1>", self._grab)
        c.bind("<B1-Motion>", lambda e: (self._finish_zoom(), c.scan_dragto(e.x, e.y, gain=1), self._scrolled()))
        c.bind("<ButtonRelease-1>", lambda e: c.configure(cursor=""))
        self.tip = ui.Tip(c, lambda: self._word, auto=False)
        self._word = ""
        for key, fn in (("Left", lambda: self.turn_page(-1)), ("Right", lambda: self.turn_page(1)), ("Home", lambda: self.jump(0)),
                          ("End", lambda: self.jump(self.n - 1)), ("Up", lambda: self._scroll(-P(60))), ("Down", lambda: self._scroll(P(60))),
                          ("Prior", lambda: self._scroll(-0.9 * c.winfo_height())), ("Next", lambda: self._scroll(0.9 * c.winfo_height()))):
            c.bind(f"<{key}>", lambda e, fn=fn: (fn(), "break")[1])

    def _build_text_panel(self):
        """To the right of the page: its recognized text"""
        P = ui.px
        self.text_panel = panel = tk.Frame(self.body, bg=ui.BG, width=P(self.TEXT_WIDTH))
        panel.pack_propagate(False)
        ui.separator(panel, vertical=True).pack(side="left", fill="y")
        head = tk.Frame(panel, bg=ui.BG)
        head.pack(fill="x", padx=(P(16), P(8)), pady=(P(8), P(4)))
        self.copy_btn = ui.Button(head, T("Copy"), self.copy_text, kind="flat", icon_name="copy")
        self.copy_btn.pack(side="right")
        ui.Tip(self.copy_btn, T("Copy all recognized text of this page. Select parts of it and press Ctrl+C to copy only those."))
        self.words_lbl = tk.Label(head, font=ui.font(14, bold=True), fg=ui.TEXT, bg=ui.BG)
        self.words_lbl.pack(side="left")
        self.find_btn = ui.Button(panel, T("Next page with recognized text"), self._next_with_text)
        bottom = tk.Frame(panel, bg=ui.BG)
        bottom.pack(fill="both", expand=True, padx=(P(16), 0), pady=(0, P(8)))
        self.text = tk.Text(bottom, wrap="word", font=ui.font(14), relief="flat", bd=0, bg=ui.BG, fg=ui.TEXT, highlightthickness=0, width=1, height=1,
                            spacing1=P(2), insertbackground=ui.TEXT, selectbackground=ui.ACCENT, selectforeground=ui.ON_ACCENT)
        bar = ui.ScrollBar(bottom, self.text.yview)
        self.text.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        # read-only, but text can be selected and copied (a disabled text field would not get the focus otherwise)
        self.text.bind("<Button-1>", lambda e: self.text.focus_set(), add="+")
        self.text.bind("<Control-a>", lambda e: (self.text.tag_add("sel", "1.0", "end-1c"), "break")[1])

    # ---------------------------------------------------------------- Content
    def show_empty(self, text):
        """Show just a sentence (or nothing) instead of a document"""
        self._clear()
        self.key = self.pdf = None
        self.c.delete("all")
        self.c.configure(scrollregion=(0, 0, 1, 1))
        self.head.pack_forget()
        self.rule.pack_forget()
        self.text_panel.pack_forget()
        self._show_word(None)
        self.notice.config(text=text)
        self.notice.place(relx=0.5, rely=0.45, anchor="center")

    def show(self, key, pdf, is_result=False, total=0, position=None):
        """Show pdf; key says which document it belongs to: if it stays the same one (the original becomes the result), the position
        stays too, otherwise it starts at the top (or at position, see position()). total: number of recognized words in the result."""
        same_one, sources, before = key == self.key and self.n, self.sources, self.sizes
        if position is None and same_one:
            position = self.position()
        try:
            with pymupdf.open(pdf) as doc:
                sizes = None if doc.needs_pass else self._sizes_of(doc)
        except Exception:                                       # noqa: BLE001 – damaged, deleted, locked, not a PDF
            sizes = []
        if not sizes:
            self.show_empty(T("No preview: the file is protected by a password.") if sizes is None else T("No preview: the file cannot be opened."))
            self.key = key
            return
        self._clear()
        self._show_word(None)
        self.notice.place_forget()
        self.key, self.pdf, self.is_result, self.total = key, Path(pdf), is_result, total
        self.sizes, self.n = [(max(1.0, w), max(1.0, h)) for w, h in sizes], len(sizes)
        if same_one and before == self.sizes:                   # the original becomes the result: looks the same until it is drawn
            self.sources = sources
        if not self.head.winfo_manager():
            self.head.pack(fill="x", padx=ui.px(8), pady=ui.px(6), before=self.body)
            self.rule.pack(fill="x", before=self.body)
        self._show_text_panel()
        self._arrange(position or (0, 0.0))

    @staticmethod
    def _sizes_of(doc):
        """Width and height of every page in points; a page that cannot be loaded stays empty and gets the size of another. [] if none can be loaded"""
        sizes = {i: (page.rect.width, page.rect.height) for i, page in good_pages(doc)}
        return [sizes.get(i) or next(iter(sizes.values())) for i in range(len(doc))] if sizes else []

    def position(self, y=0):
        """What can be seen y pixels below the upper edge: (page, share of its height)"""
        self._finish_zoom()
        if not self.top:                                       # not arranged yet because the window is showing something else
            return self._wanted or (0, 0.0)
        y = self.c.canvasy(y)
        i = self._page_at(y)
        return i, (y - self.top[i]) / max(1, self.places[i][3])

    def _page_at(self, y):
        return max(0, min(self.n - 1, bisect.bisect_right(self.top, y) - 1))

    # ---------------------------------------------------------------- Size and position
    def _resized(self, e=None):
        self.text_panel.configure(width=min(ui.px(self.TEXT_WIDTH), round(self.body.winfo_width() * 0.42)))       # the page keeps its space
        self._finish_zoom()
        ui.cancel_later(self, self._size_job)                   # only draw again when the size has stood still for a while
        self._size_job = ui.later(self, 120, self._arrange)
        self._scrolled()

    def _factor(self, zoom=None):
        """Pixels per point of the PDF for the chosen size"""
        margin, z, now = 2 * ui.px(self.GAP), zoom or self.view["zoom"], min(self.page, self.n - 1)
        w, h = max(50, self.c.winfo_width() - margin), max(50, self.c.winfo_height() - margin)
        width = w / max(b for b, _ in self.sizes)
        f = dict(width=min(width, self._one() * self.WIDTH_AT_MOST / 100), window=min(w / self.sizes[now][0], self._one() * self.STEPS[-1] / 100),
                 page=min(width, h / self.sizes[now][1])).get(z) or self._one() * z / 100
        return max(0.05, f)

    @staticmethod
    def _one():
        """Pixels per point at 100 %"""
        return ui.S * 96 / 72

    def _layout(self, f):
        """Pages one below the other at f pixels per point: [(x, y, width, height)], width and height of the whole"""
        d = ui.px(self.GAP)
        sizes = [(max(1, int(b * f)), max(1, int(h * f))) for b, h in self.sizes]
        width, places, top = max(self.c.winfo_width(), max(b for b, _ in sizes) + 2 * d), [], d
        for b, h in sizes:
            places.append(((width - b) // 2, top, b, h))
            top += h + d
        return places, width, max(top, self.c.winfo_height())

    def _arrange(self, position=None, y=0, corner=None):
        """Put the pages one below the other and start drawing; position (page, share) goes y pixels below the upper edge, without it
        whatever is there stays there. corner: instead, directly what is at the top left of the window"""
        self._size_job = None
        if not self.n or self.c.winfo_width() < 40:
            self._wanted = position or self._wanted
            return
        if corner is None:
            position = position or self.position(y)
        ui.stop(self, "scroll")
        self._target = None
        before, old, c, d = self.f, self.places, self.c, ui.px(self.GAP)
        self.f = self._factor()
        self.places, width, height = self._layout(self.f)
        self.top = [y_ for _, y_, _, _ in self.places]
        c.delete("all")
        self._pointer = None
        if self.f != before or len(old) != self.n:
            self.images, self.parts, self.boxes = {}, {}, {}
        for x, o, b, h in self.places:
            c.create_rectangle(x - 1, o - 1, x + b, o + h, fill="#ffffff", outline=ui.SEPARATOR)
        for i in self.images:                                   # the same size, only placed differently: draw nothing again
            dx, dy = self.places[i][0] - old[i][0], self.places[i][1] - old[i][1]
            self.boxes[i] = [(x0 + dx, y0 + dy, x1 + dx, y1 + dy, w) for x0, y0, x1, y1, w in self.boxes.get(i, ())]
            self._place(i)
        c.configure(scrollregion=(0, 0, width, height))
        if corner is None:
            i, share = min(position[0], self.n - 1), position[1]
            corner = (width - c.winfo_width()) / 2, self.top[i] + share * self.places[i][3] - (d if not share else 0) - y
        corner = round(max(0, min(corner[0], width - c.winfo_width()))), round(max(0, min(corner[1], height - c.winfo_height())))
        c.xview_moveto(corner[0] / width)
        c.yview_moveto(corner[1] / height)
        self._cover(corner)
        self._show_zoom(self.f)
        self._scrolled()

    # ---------------------------------------------------------------- Zoom
    def zoom_by(self, direction):
        """One step larger or smaller; what is in the middle stays there"""
        if self.n:
            now = (self._z.target if self._z else self.f) / self._one() * 100
            candidates = [s for s in self.STEPS if (s > now + 1 if direction > 0 else s < now - 1)]
            if candidates:
                self.set_zoom(candidates[0 if direction > 0 else -1])

    def set_zoom(self, zoom):
        """Zoom in percent (around the middle), "window" or "width" (what is at the top stays at the top) or "page" (the whole page)"""
        if not self.top or self.c.winfo_width() < 40:
            self.view["zoom"] = zoom
            return
        w, h, d = self.c.winfo_width(), self.c.winfo_height(), ui.px(self.GAP)
        self._zoom_to(self._factor(zoom), zoom, (w / 2, h / 2 if type(zoom) is int else 0),
                       anchor=(self.page, self.sizes[self.page][0] / 2, 0, 0, (w / 2, d)) if zoom == "page" else None)

    def _zoom_wheel(self, delta, place):
        """Wheel with Ctrl or two fingers: without steps, and what is under the mouse stays there"""
        if self.top:
            raw = (self._z.raw if self._z and self._z.raw else (self._z.target if self._z else self.f) / self._one() * 100) * self.NOTCH ** (delta / 120)
            bottom = min(self.STEPS[0], self._factor("page") / self._one() * 100)
            raw = max(bottom, min(self.STEPS[-1], raw))
            self._zoom_to(self._one() * round(raw) / 100, max(10, round(raw)), place, raw)

    def _zoom_to(self, f, mode, place, raw=None, anchor=None):
        """Softly to f pixels per point; what is at the point place of the window stays there. If a zoom is already running, it only gets a new target."""
        z = self._z
        if z is None:
            self._scroll(0)                                      # end a movement in progress
            self._show_word(None)
            ui.cancel_later(self, self._paint_job)
            self._paint_job = None
            self.c.update_idletasks()                           # whatever Tk still has to paint, now; after that the window does not belong to it for a while
            z = self._z = SimpleNamespace(f=self.f, places=self.places, corner=(self.c.canvasx(0), self.c.canvasy(0)), job=None, running=False, place=None)
        if anchor or z.place != place:
            z.place, z.anchor = place, anchor or self._anchor(place)
        z.target, z.mode, z.raw = f, mode, raw
        if not z.running:
            ui.cancel_later(self, z.job)
            z.running, z.time = True, time.perf_counter() - 0.015
            self._zoom_step(z)

    def _anchor(self, place):
        """Position of the document at the point place of the window: (page, points from the left, points from the top, pixels above or below the page, place)"""
        z = self._z
        x, y = z.corner[0] + place[0], z.corner[1] + place[1]
        i = max(0, min(self.n - 1, bisect.bisect_right([o for _, o, _, _ in z.places], y) - 1))
        left, top, _, h = z.places[i]
        v = max(0, min(h, y - top))
        return i, (x - left) / z.f, v / z.f, y - top - v, place

    def _zoom_step(self, z):
        """One frame on the way to the target: each one comes closer by the same share, which depends on the time that has passed"""
        if self._z is not z:                                    # brought to an end in the meantime, for example because the window has changed
            return
        now = time.perf_counter()
        z.f *= (z.target / z.f) ** (1 - math.exp((z.time - now) / self.LAZINESS))
        z.time = now
        arrived = abs(math.log(z.target / z.f)) < 0.001
        if arrived:
            z.f = z.target
        z.places, width, height = self._layout(z.f)
        (i, u, v, rest, place), w, h = z.anchor, self.c.winfo_width(), self.c.winfo_height()
        z.corner = max(0, min(width - w, z.places[i][0] + u * z.f - place[0])), max(0, min(height - h, z.places[i][1] + v * z.f + rest - place[1]))
        self._paint_zoom()
        self.vertical_bar.set(z.corner[1] / height, (z.corner[1] + h) / height)
        self.horizontal_bar.set(z.corner[0] / width, (z.corner[0] + w) / width)
        self._show_zoom(z.f)
        z.running = not arrived
        z.job = ui.later(self, self.REST_MS, self._finish_zoom) if arrived else ui.next_frame(self, lambda: self._zoom_step(z))

    def _paint_zoom(self):
        if self._z:
            ui.paint_directly(self.c, self._stretched(self._z.f, self._z.places, self._z.corner))

    def _finish_zoom(self):
        """Bring a zoom to an end, even in the middle of the movement: arrange the pages and draw them sharply"""
        z, self._z = self._z, None
        if z:
            ui.cancel_later(self, z.job)
            self.view["zoom"] = z.mode
            self._arrange(corner=z.corner)

    def _show_zoom(self, f):
        self.zoom_btn.config(text=T("{n}%", n=round(f / self._one() * 100)))
        self.width_btn.config(on=abs(f / self._factor("window") - 1) < 0.004)

    def _stretched(self, f, places, corner):
        """The content of the window at f pixels per point, stretched from what is already drawn (BGR)"""
        w, h = self.c.winfo_width(), self.c.winfo_height()
        if self._buffer is None or self._buffer.shape[:2] != (h, w + 3 & ~3):
            self._buffer = np.empty((h, w + 3 & ~3, 3), np.uint8)
        image = self._buffer
        cv2.rectangle(image, (0, 0), (w + 3, h), _bgr(ui.DOC), -1)
        for i in range(max(0, bisect.bisect_right([y for _, y, _, _ in places], corner[1]) - 1), self.n):
            x, y, b, tall = places[i][0] - corner[0], places[i][1] - corner[1], *places[i][2:]
            if y >= h:
                break
            l, o = round(x), round(y)
            cv2.rectangle(image, (l - 1, o - 1), (l + b, o + tall), _bgr(ui.SEPARATOR))
            cv2.rectangle(image, (l, o), (l + b - 1, o + tall - 1), (255, 255, 255), -1)
            for (x0, y0, bv, hv), fv, sizes in self.sources.get(i, ()):
                s, k = f / fv, 0
                while s * 2 ** k < 0.6 and min(sizes[k].shape[:2]) > 8:         # strongly reduced it would flicker: take half, a quarter … of the size
                    k += 1
                    if k == len(sizes):
                        sizes.append(cv2.resize(sizes[-1], None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA))
                a = sizes[k]
                sx, sy, left, top = bv * s / a.shape[1], hv * s / a.shape[0], x + x0 * s, y + y0 * s
                l1, r1 = max(0, l, round(left)), min(w, l + b, round(left + bv * s))
                o1, u1 = max(0, o, round(top)), min(h, o + tall, round(top + hv * s))
                if l1 < r1 and o1 < u1:                         # (the middle of a pixel is at + 0.5)
                    matrix = np.float32([[sx, 0, left - l1 + 0.5 * (sx - 1)], [0, sy, top - o1 + 0.5 * (sy - 1)]])
                    cv2.warpAffine(a, matrix, (r1 - l1, u1 - o1), dst=image[o1:u1, l1:r1], flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            if self.view["words"] and f * 12 >= ui.px(5) and len(self.frames.get(i, ())):
                p = self.frames[i] * f + (x, y, x, y)
                p = np.rint(p[(p[:, 3] > 0) & (p[:, 1] < h)][:, [0, 1, 2, 1, 2, 3, 0, 3]]).astype(np.int32)
                cv2.polylines(image, list(p.reshape(-1, 4, 2)), True, _bgr(BLUE))
        return image

    def _cover(self, corner):
        """Show what is not drawn sharply yet as a stretched image in the meantime"""
        a, b = self._visible_pages()
        self._cover_image = None
        if any(self._needs_drawing(i) and i in self.sources for i in range(a, b + 1)):
            image = self._stretched(self.f, self.places, corner)
            self._cover_image = ImageTk.PhotoImage(Image.frombuffer("RGB", image.shape[1::-1], image, "raw", "BGR", 0, 1))
            self.c.create_image(*corner, anchor="nw", image=self._cover_image, tags="cover")

    def _zoom_menu(self):
        if ui.Menu.just_closed(self.zoom_btn):
            return
        choices, now = ["window", "page", None, 50, 75, 100, 150, 200], "window" if self.width_btn.on else self.view["zoom"]
        texts = {"window": T("Fit width"), "page": T("Fit page")}
        ui.Menu(self.zoom_btn, [w and dict(text=texts.get(w) or T("{n}%", n=w), shortcut=T("Ctrl+0") if w == "window" else "", command=lambda w=w: self.set_zoom(w))
                                 for w in choices], chosen=choices.index(now) if now in choices else None).below(self.zoom_btn)

    # ---------------------------------------------------------------- Scrolling
    def _bar_y(self, *args):
        self._finish_zoom()
        self.c.yview(*args)
        self._scrolled()

    def _bar_x(self, *args):
        self._finish_zoom()
        self.c.xview(*args)
        self._scrolled()

    def _scroll(self, pixels, soft=False):
        """Scroll by this many pixels; soft: gliding, and what is added in the meantime makes the way longer"""
        self._finish_zoom()
        c, now = self.c, self.c.canvasy(0)
        height = float((c.cget("scrollregion").split() or [0, 0, 0, 1])[3])
        if self._exact is not None and round(self._exact) == now:                 # do not lose fractions of a pixel (touchpad)
            now = self._exact
        target = max(0.0, min(height - c.winfo_height(), (now if self._target is None else self._target) + pixels))
        ui.stop(self, "scroll")
        self._target, self._exact = target if soft else None, target

        def step(y):
            c.yview_moveto(round(y) / height)
            self._scrolled()
        if soft:
            ui.animate(self, "scroll", now, target, 140, step, on_done=lambda: setattr(self, "_target", None), frames=True)
        else:
            step(target)

    def wheel(self, e):
        self._show_word(None)
        if e.state & 0x0004:
            self._zoom_wheel(e.delta, (e.x, e.y))
        elif e.state & 0x0001:                                  # Shift: sideways
            self._bar_x("scroll", round(-e.delta / 120 * ui.px(90)), "units")
        else:
            self._scroll(-e.delta / 120 * ui.px(90), soft=abs(e.delta) >= 120)      # a touchpad already scrolls softly by itself

    def _grab(self, e):
        self._finish_zoom()
        self.c.focus_set()
        self._show_word(None)
        self.c.scan_mark(e.x, e.y)
        self.c.configure(cursor="fleur")

    def jump(self, i):
        """Bring page i to the upper edge"""
        if self.top:
            i = max(0, min(self.n - 1, i))
            self._scroll(0)                                      # end a movement in progress
            self.c.yview_moveto(max(0, self.top[i] - ui.px(self.GAP)) / float(self.c.cget("scrollregion").split()[3]))
            self._scrolled(target=i)

    def turn_page(self, direction):
        self.jump(self.page + direction)

    def _scrolled(self, target=None):
        """After every movement: update the page number, the text next to it and missing pages. target: page that was jumped to; at the end
        of the document it cannot move all the way up and still counts as the one shown"""
        if not self.n or not self.top or self._z:
            return
        s = self._page_at(self.c.canvasy(self.c.winfo_height() // 3)) if target is None else target
        if s != self.page or self.page_lbl.cget("text") == "":
            self.page = s
            self._text_soon()
        self.page_lbl.config(text=T("Page {page} of {n}", page=s + 1, n=self.n))
        self.back_btn.config(state="normal" if s > 0 else "disabled")
        self.next_btn.config(state="normal" if s < self.n - 1 else "disabled")
        for b in (self.words_btn, self.text_btn, self.open_btn):
            b.config(state="normal" if self.is_result else "disabled")
        if self._paint_job is None:
            self._paint_job = ui.later(self, 1, self._paint)

    # ---------------------------------------------------------------- Drawing
    def _visible(self, i, margin=0.0):
        """Part of page i in the window, in pixels of the page: (x0, y0, x1, y1), extended all around by margin window widths or heights;
        None: nothing"""
        x, y, b, h = self.places[i]
        w, tall = self.c.winfo_width(), self.c.winfo_height()
        x0, y0 = self.c.canvasx(0) - x, self.c.canvasy(0) - y
        if y0 + tall <= 0 or y0 >= h:
            return None
        return max(0, int(x0 - margin * w)), max(0, int(y0 - margin * tall)), min(b, int(x0 + (1 + margin) * w)), min(h, int(y0 + (1 + margin) * tall))

    def _needs_drawing(self, i):
        """Does page i still have to be drawn, or a new part of a large one?"""
        part = self._visible(i) if self.places[i][2] * self.places[i][3] > self.LARGE else ()
        if part == ():
            return i not in self.images
        arrived = self.parts.get(i)
        return part is not None and (arrived is None or part[0] < arrived[0] or part[1] < arrived[1] or part[2] > arrived[2] or part[3] > arrived[3])

    def _visible_pages(self):
        """First and last page in the window"""
        top = self.c.canvasy(0)
        return self._page_at(top), self._page_at(top + self.c.winfo_height())

    def _paint(self):
        """Draw one missing page, then the next; in between, the program stays responsive. Forget pages far away; a small image of them
        is kept for stretching."""
        self._paint_job = None
        if not self.top or self._z:
            return
        a, b = self._visible_pages()
        for i in [i for i in self.images if not a - 2 <= i <= b + 2]:
            for d in (self.images, self.parts, self.boxes):
                d.pop(i, None)
            self.c.delete(f"s{i}")
            self.sources[i] = [_smaller(v, self.SMALL) for v in self.sources.get(i, ())[:1]]
        for i in sorted(self.sources, key=lambda i: abs(i - a))[60:]:
            del self.sources[i]
        missing = [i for i in (*range(a, b + 1), b + 1, a - 1) if 0 <= i < self.n and self._needs_drawing(i)]
        if missing:
            self._draw_page(missing[0])
        if not any(a <= i <= b for i in missing[1:]) and self._cover_image:
            self.c.delete("cover")
            self._cover_image = None
        if len(missing) > 1:
            self._paint_job = ui.later(self, 1, self._paint)
        elif self._doc and not self._ahead_job:
            self._ahead_job = ui.later(self, 150, self._prepare_ahead)

    def _prepare_ahead(self):
        """Small images of the pages all around, one after the other, as long as there is nothing else to do"""
        self._ahead_job = None
        if self._z or self._paint_job or not self.top:           # _paint starts it again afterwards
            return
        a, b = self._visible_pages()
        for i in sorted(range(max(0, a - self.AHEAD), min(self.n, b + self.AHEAD + 1)), key=lambda i: max(a - i, i - b)):
            if i not in self.sources:
                t, self.sources[i] = time.perf_counter(), []
                f = (self.SMALL / (self.sizes[i][0] * self.sizes[i][1])) ** 0.5
                with contextlib.suppress(Exception), self._opened() as doc:
                    pix = doc[i].get_pixmap(matrix=pymupdf.Matrix(f, f), alpha=False)
                    self.sources[i] = [((0, 0, pix.width, pix.height), f, [_as_bgr(pix)])]
                if time.perf_counter() - t < 0.1:               # otherwise it is too much to do on the side
                    self._ahead_job = ui.later(self, 25, self._prepare_ahead)
                return

    @contextlib.contextmanager
    def _opened(self):
        """The PDF for reading. It is brought into memory once: the file stays free, and a scan that has been unpacked once does not have to be
        unpacked again at the next zoom. Huge ones are briefly opened every time instead."""
        if self._doc is None and self.pdf.stat().st_size <= self.IN_MEMORY:
            self._doc = pymupdf.open(stream=self.pdf.read_bytes(), filetype=self.pdf.suffix[1:] or "pdf")
        if self._doc is not None:
            yield self._doc
        else:
            with pymupdf.open(self.pdf) as doc:
                yield doc

    def _draw_page(self, i):
        x, y, b, h = self.places[i]
        part = self._visible(i, margin=0.5) if b * h > self.LARGE else None
        self.images[i], self.parts[i] = None, part
        try:
            with self._opened() as doc:
                page = doc[i]
                # to whole pixels: a last row that is only partly covered would be a light line below dark pages
                mat = pymupdf.Matrix((b - 0.01) / page.rect.width, (h - 0.01) / page.rect.height)
                pix = page.get_pixmap(matrix=mat, alpha=False, clip=pymupdf.Rect(part) * ~mat if part else None)
                rotation = page.rotation_matrix * mat               # word boxes without rotation -> rotated, scaled page
                if self.is_result and i not in self.words:
                    self.words[i] = ocr_words_of(page)
        except Exception:                                       # noqa: BLE001 – the page stays empty, the others go on
            return
        self.images[i] = ImageTk.PhotoImage(Image.frombuffer("RGB", (pix.width, pix.height), pix.samples, "raw", "RGB", pix.stride, 1)), pix.x, pix.y
        new = _smaller(((pix.x, pix.y, pix.width, pix.height), self.f, [_as_bgr(pix)]), self.SOURCE)
        self.sources[i] = self.sources.get(i, [])[:1] + [new] if part else [new]                # below the visible part, the whole page from before stays
        if i not in self.boxes:
            self.boxes[i] = []
            for word, rect in self.words.get(i, ()):
                r = pymupdf.Rect(rect) * rotation
                r.normalize()
                self.boxes[i].append((x + r.x0, y + r.y0, x + r.x1, y + r.y1, word))
            self.frames[i] = (np.array([k[:4] for k in self.boxes[i]], np.float32).reshape(-1, 4) - (x, y, x, y)) / self.f
            if i == self.page:
                self._text_soon()
        self._place(i)

    def _place(self, i):
        """Put the finished image of page i in its place, the frames of the words on top"""
        self.c.delete(f"b{i}")                                  # the previous part
        if self.images[i]:
            image, dx, dy = self.images[i]
            self.c.create_image(self.places[i][0] + dx, self.places[i][1] + dy, anchor="nw", image=image, tags=(f"s{i}", f"b{i}"))
        self._outline(i)

    def _outline(self, i):
        self.c.delete(f"w{i}")
        if self.view["words"] and self.f * 12 >= ui.px(5):       # smaller, there would only be strokes
            for x0, y0, x1, y1, _ in self.boxes.get(i, ()):
                self.c.create_rectangle(x0, y0, x1, y1, outline=BLUE, tags=(f"w{i}", f"s{i}", "word"))

    def _mouse(self, e):
        if self._z:
            return
        x, y = self.c.canvasx(e.x), self.c.canvasy(e.y)
        hits = [b for b in self.boxes.get(self._page_at(y), ()) if b[0] - 1 <= x <= b[2] + 1 and b[1] - 1 <= y <= b[3] + 1] if self.n else []
        self._show_word(min(hits, key=lambda b: (b[2] - b[0]) * (b[3] - b[1])) if hits else None)         # the smallest of several

    def _show_word(self, box):
        """Highlight the word under the mouse and show what was read"""
        if box == self._pointer:
            return
        self._pointer = box
        self.c.delete("pointer")
        if box is None:
            self.tip.hide()
            return
        x0, y0, x1, y1, self._word = box
        self.c.create_rectangle(x0 - 1, y0 - 1, x1 + 1, y1 + 1, outline="#d06a00", width=ui.px(2), tags="pointer")
        self.tip.schedule(at=(self.c.winfo_rootx() + round(x0 - self.c.canvasx(0)) - ui.px(10), self.c.winfo_rooty() + round(y1 - self.c.canvasy(0)) - ui.px(12)), at_once=True)

    # ---------------------------------------------------------------- Words and text
    def toggle_words(self):
        self.view["words"] = not self.view["words"]
        self.words_btn.config(on=self.view["words"])
        for i in self.boxes:
            self._outline(i)

    def toggle_text(self):
        self.view["text"] = not self.view["text"]
        self.text_btn.config(on=self.view["text"])
        self._show_text_panel()

    def _show_text_panel(self):
        wanted = bool(self.view["text"] and self.is_result and self.n)
        if wanted and not self.text_panel.winfo_manager():
            self.text_panel.pack(side="right", fill="y", before=self.sheet)
        elif not wanted:
            self.text_panel.pack_forget()
        if wanted:
            self._text_soon()

    def _text_soon(self):
        ui.cancel_later(self, self._text_job)                      # when scrolling quickly, only the page it ends on
        self._text_job = ui.later(self, 80, self._fill_text)

    def page_words(self, i):
        """Recognized words of page i (read if that has not happened yet)"""
        if i not in self.words:
            try:
                with self._opened() as doc:
                    self.words[i] = ocr_words_of(doc[i])
            except Exception:                                   # noqa: BLE001
                self.words[i] = []
        return self.words[i]

    def _fill_text(self):
        self._text_job = None
        if not (self.n and self.is_result and self.view["text"]):
            return
        w = self.page_words(self.page)
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", reading_text(w) if w else T("There is no recognized text on this page.") if self.total else
                         T("This file has no recognized text. Its text comes from the PDF itself."))
        self.text.config(state="disabled", fg=ui.TEXT if w else ui.TEXT2)
        self.words_lbl.config(text=words_text(len(w)) if w else T("Recognized text"))
        self.copy_btn.config(state="normal" if w else "disabled")
        if not w and self.total:
            self.find_btn.pack(side="bottom", padx=ui.px(16), pady=ui.px(12), anchor="w")
        else:
            self.find_btn.pack_forget()

    def _next_with_text(self):
        """To the next page with recognized text, after the last one from the beginning again"""
        for k in range(1, self.n + 1):
            i = (self.page + k) % self.n
            if self.page_words(i):
                self.jump(i)
                return

    def copy_text(self):
        """Put the whole recognized text of the page (in reading order) on the clipboard"""
        w = self.page_words(self.page) if self.n and self.is_result else []
        if not w:
            self.bell()
            return
        self.clipboard_clear()
        self.clipboard_append(reading_text(w))
        self.copy_btn.config(text=T("Copied"), icon_name="check")
        ui.cancel_later(self, self._copied_job)
        self._copied_job = ui.later(self, 1800, lambda: self.copy_btn.config(text=T("Copy"), icon_name="copy"))
