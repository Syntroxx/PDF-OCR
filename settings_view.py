"""Settings page of the main window: the sections on the left, the settings of the chosen one on the right. Every change applies immediately."""

import os
import threading
import tkinter as tk
import webbrowser

from PIL import Image, ImageTk

import updater
import engine
import widgets as ui
import modules
from language import T, active_language

PROJECT = "https://github.com/Syntroxx/PDF-OCR"
SECTIONS = (("recognition", "Recognition", "scan"), ("saving", "Saving", "save"), ("appearance", "Appearance", "color"),
            ("modules", "Modules", "modules"), ("info", "About", "info"))
LEVEL_CHOICE = (("fast", "Fast", "For clean, digitally created PDFs."),
               ("normal", "Normal", "Thorough text recognition with Tesseract."),
               ("best", "Best", "Also reads scans and images with PaddleOCR. Much more accurate for tables, diagrams and difficult originals, about "
                                   "twice as slow."))
FRAKTUR_CHOICE = (("auto", "Automatic", "Detects blackletter type by itself."), ("always", "Always", "Also reads every page with the blackletter model."),
                ("off", "Off", "Without the blackletter model."))
THEME_CHOICE = (("auto", "Same as Windows"), ("light", "Light"), ("dark", "Dark"))
LANGUAGE_CHOICE = (("auto", "Same as Windows"), ("de", "Deutsch"), ("en", "English"))
MODULE_CHOICE = (("paddleocr", "PaddleOCR", "Reads scans and images with accuracy “Best”."),
               ("formulas", "Formula recognition", "Writes formulas as readable text. Needs PaddleOCR."),
               ("hw", "Handwriting recognition with GLM-OCR", "Reads handwriting and formulas even without an NVIDIA graphics card. Needs PaddleOCR."),
               ("vl", "Handwriting recognition with Qwen", "Reads handwriting on the NVIDIA graphics card. Needs PaddleOCR."),
               ("kurrent", "Old German handwriting", "Reads Kurrent and Sütterlin, even without an NVIDIA graphics card. Needs PaddleOCR."))


def accuracy_choice(app):
    """Accuracy levels for a dropdown; "Best" only if PaddleOCR is there or can be downloaded (then it says how much).
    If a handwriting model reads along, the explanation says so."""
    hand = "" if not (app.vl_ok and app.var_vl.get()) else " " + (
        T("Handwriting is read by Qwen on the graphics card.") if app.writer == "Qwen" else T("Handwriting is read by GLM-OCR."))
    download = " " + T("First downloads PaddleOCR ({amount}).", amount=modules.amount(modules.missing_bytes("paddleocr"))) if "paddleocr" in app.missing else ""
    return [(w, T(t), T(h) + (hand + download if w == "best" else "")) for w, t, h in LEVEL_CHOICE if w != "best" or app.paddle_ok or download]


class SettingsView(tk.Frame):
    """app: the main window; it owns the values (var_…) and downloads missing modules."""

    def __init__(self, parent, app, section="recognition"):
        super().__init__(parent, bg=ui.BG)
        P, self.app = ui.px, app
        self.rows, self.state_labels, self.nav, self.pages = {}, {}, {}, {}      # rows: setting -> (control, heading)
        self.module_cards = {}                                        # module -> (line with its state, button)
        left = tk.Frame(self, bg=ui.BG, width=P(230))
        left.pack_propagate(False)
        left.pack(side="left", fill="y", padx=P(6), pady=P(8))
        ui.separator(self, vertical=True).pack(side="left", fill="y")
        right = tk.Frame(self, bg=ui.BG)
        right.pack(side="left", fill="both", expand=True)
        for name, text, symbol in SECTIONS:
            self.nav[name] = ui.NavItem(left, T(text), symbol, lambda n=name: self.show(n))
            self.nav[name].pack(fill="x", pady=(0, P(2)))
            self.pages[name] = ui.ScrollArea(right, at_most=860)
            page = tk.Frame(self.pages[name].inner, bg=ui.BG)
            page.pack(fill="x", padx=P(24), pady=P(20))
            getattr(self, "_" + name)(page)
        self.show_extras()
        self.show(section)

    def show(self, section):
        self.section = section
        if section == "modules":
            self._measure_sizes()
        for name, page in self.pages.items():
            self.nav[name].select(name == section)
            if name == section:
                page.pack(fill="both", expand=True)
            else:
                page.pack_forget()

    def _text(self, parent, text, size=12, color=None, **kw):
        return tk.Label(parent, text=text, font=ui.font(size, **kw), fg=color or ui.TEXT2, bg=parent.cget("bg"), anchor="w", justify="left")

    def _row(self, page, key, title, text, control, state=False):
        """A setting as a card: heading and explanation on the left (state: below them, how far a module has been downloaded), on the right the
        control that control(parent) builds"""
        card = ui.Card(page)
        card.pack(fill="x", pady=(0, ui.px(4)))
        element = control(card.body)
        element.pack(side="right", padx=(ui.px(24), 0))
        left = tk.Frame(card.body, bg=ui.CARD)
        left.pack(side="left", fill="x", expand=True)
        lbl = [self._text(left, title, 14, ui.TEXT)] + ([self._text(left, text)] if text else [])
        if state:
            self.state_labels[key] = self._text(left, self.app.download_state(key), color=ui.ACCENT_TEXT)
            lbl.append(self.state_labels[key])
        for x in lbl:
            x.pack(fill="x")
        left.bind("<Configure>", lambda e: [x.config(wraplength=max(1, e.width)) for x in lbl])
        self.rows[key] = element, lbl[0]

    # ---------------------------------------------------------------- Sections
    def _recognition(self, s):
        a = self.app
        self._row(s, "paddleocr", T("Accuracy"),
                    T("“Best” reads scans, tables and difficult originals much more accurately but takes about twice as long.")
                    if a.paddle_ok or "paddleocr" in a.missing else T("“Best” is not set up: {reason}", reason=a.paddle_why),
                    lambda p: ui.Dropdown(p, accuracy_choice(a), a.var_accuracy, command=a.accuracy_chosen, min_width=150), state="paddleocr" in a.missing)
        # Formulas and handwriting only exist with "Best"; if the module is missing, its switch downloads it
        for name, var, there, text in (
                ("formulas", a.var_formulas, a.formulas_ok, T("Writes formulas as readable text, e.g. √(5² + 2²) = √29. GLM-OCR takes a few seconds "
                                                              "per formula.") if a.glm_formulas else
                                                            T("Writes formulas as readable text, e.g. √(5² + 2²) = √29. About 8 seconds per formula, "
                                                              "much faster with a graphics card.")),
                ("vl", a.var_vl, a.writer == "Qwen", T("Pages that look like handwriting are also read by the Qwen model on the NVIDIA graphics card, "
                                                       "20 to 40 seconds per page. Formulas and PaddleOCR then run there too.")),
                ("hw", a.var_vl, a.writer == "GLM-OCR", T("Pages that look like handwriting are also read by the GLM-OCR model, in ten seconds to two "
                                                          "minutes per page depending on the computer.")),
                ("kurrent", a.var_script, a.script_ok, T("Pages in Kurrent or Sütterlin, the old German scripts, are read by the Kurrent Transcriber model, in a few "
                                                         "seconds to a minute per page depending on the computer."))):
            if there:
                self._row(s, name, T(modules.NAMES[name]), text, lambda p, v=var: ui.Toggle(p, v))
            elif name in a.missing and not (name == "hw" and a.nvidia):
                if name == "vl":
                    text += " " + T("Needs 12 GB of graphics memory if possible and 16 GB of disk space.")
                self._row(s, name, T(modules.NAMES[name]), text, state=True,
                            control=lambda p, n=name: ui.Toggle(p, a.var_module[n], command=lambda: a.module_switched(n)))
        if engine.FRAKTUR_LANG:                                 # only with a Fraktur model in tessdata
            self._row(s, "fraktur", T("Blackletter (Fraktur)"), T("Old prints in blackletter type."),
                        lambda p: ui.Dropdown(p, [(w, T(t), T(h)) for w, t, h in FRAKTUR_CHOICE], a.var_fraktur, min_width=150))
        self._row(s, "rotate", T("Straighten pages"), T("Straightens skewed, sideways and upside-down pages for reading. The look of the PDF does "
                                                            "not change."), lambda p: ui.Toggle(p, a.var_rotate))

    def _saving(self, s):
        a = self.app
        self._row(s, "auto_save", T("Save next to the original"), T("Puts every result into the folder of the original right away. Existing files "
                                                                       "are never overwritten."), lambda p: ui.Toggle(p, a.var_auto_save))

        def area(parent):
            f = tk.Frame(parent, bg=ui.CARD)
            ui.TextField(f, a.var_suffix, 96).pack(side="left")
            self._text(f, ".pdf", 14).pack(side="left", padx=(ui.px(6), 0))
            return f
        self._row(s, "suffix", T("Name suffix"), T("Is added to the name of the result. Files whose name already ends like this count as earlier "
                                                    "results and are skipped when adding."), area)
        self._row(s, "open", T("Open the folder after exporting"), "", lambda p: ui.Toggle(p, a.var_open))

    def _appearance(self, s):
        a = self.app
        self._row(s, "design", T("Theme"), "", lambda p: ui.Dropdown(p, [(w, T(t)) for w, t in THEME_CHOICE], a.var_theme, command=a.set_theme_choice, min_width=150))
        self._row(s, "language", T("Language"), T("Language of the program. It detects the language of your documents by itself."),
                    lambda p: ui.Dropdown(p, [(w, T(t)) for w, t in LANGUAGE_CHOICE], a.var_language, command=a.set_language, min_width=150))

    def _modules(self, s):
        self._text(s, T("PDF-OCR also works without these modules, then with Tesseract only. You can download removed modules again at any time."), 14, ui.TEXT).pack(
            fill="x", pady=(0, ui.px(12)))
        for name, title, text in MODULE_CHOICE:
            if name == "hw" and self.app.nvidia:
                title, text = "Formula recognition with GLM-OCR", "Reads formulas faster and more accurately than the module “Formula recognition”. Needs PaddleOCR."
            if modules.folders(name) or name in self.app.missing:
                card = ui.Card(s)
                card.pack(fill="x", pady=(0, ui.px(4)))
                button = ui.Button(card.body, "", lambda n=name: self.app.module_button(n), min_width=110)
                newer = name in self.app.outdated              # then this button updates it, and another one removes it
                button.pack(side="right", padx=(ui.px(8 if newer else 24), 0))
                if newer:
                    ui.Button(card.body, T("Remove"), lambda n=name: self.app.remove_module(n), kind="flat").pack(side="right", padx=(ui.px(24), 0))
                left = tk.Frame(card.body, bg=ui.CARD)
                left.pack(side="left", fill="x", expand=True)
                self._text(left, T(title), 14, ui.TEXT).pack(fill="x")
                self._text(left, T(text)).pack(fill="x")
                state = self._text(left, "", color=ui.ACCENT_TEXT)
                state.pack(fill="x")
                self.module_cards[name] = state, button
                self.write_module(name)

    def _measure_sizes(self):
        """Count the size of the downloaded modules in the background and add it"""
        to_count = [n for n in self.module_cards if n not in self.app.module_sizes and modules.folders(n)]

        def count():
            for n in to_count:
                self.app.msgs.put(("module_size", n, modules.used_bytes(n)))
        if to_count:
            threading.Thread(target=count, daemon=True).start()

    def write_module(self, name):
        """State of a module and what its button does right now"""
        if name in self.module_cards:
            state, button = self.module_cards[name]
            text, action = self.app.module_state(name)
            state.config(text=text)
            button.config(text=action or T("Remove"), state="normal" if action else "disabled")

    def _info(self, s):
        P = ui.px
        head = tk.Frame(s, bg=ui.BG)
        head.pack(fill="x", pady=(0, P(12)))
        try:
            image = Image.open(engine.HERE / "pdf-ocr.ico")
            self.logo = ImageTk.PhotoImage(image.convert("RGBA").resize((P(48), P(48)), Image.LANCZOS))
            tk.Label(head, image=self.logo, bg=ui.BG).pack(side="left", padx=(0, P(16)))
        except OSError:
            pass
        self._text(head, "PDF-OCR", 20, ui.TEXT, title=True).pack(anchor="w")
        self._text(head, T("Version {version}", version=self.app.version), 14).pack(anchor="w")
        self.update_area = tk.Frame(s, bg=ui.BG)
        self.update_area.pack(fill="x", pady=(0, P(16)))
        self.write_update()
        self._text(s, T("Makes scanned PDFs searchable. Everything runs on this computer, nothing is uploaded."), 14, ui.TEXT).pack(anchor="w", pady=(0, P(12)))
        manual = "README.txt" if active_language() == "en" else "LIESMICH.txt"
        for text, target in ((T("Manual"), manual), (T("Licenses"), "LICENSES.txt"), (T("Project page on GitHub"), PROJECT),
                           (T("Report a problem"), PROJECT + "/issues")):
            if not target.startswith("https:"):
                target = next((p for p in (engine.HERE / target, engine.HERE / "docs" / target) if p.is_file()), None)
            if target:
                ui.Button(s, text, lambda z=target: self._open(z), kind="flat", icon_name="extern").pack(anchor="w", pady=P(1))

    def write_update(self):
        """New version: look for it, show what it brings, download and install it (state in app.new_version)"""
        P, app, update, area = ui.px, self.app, self.app.new_version, self.update_area
        for w in area.winfo_children():
            w.destroy()
        if not update.found:
            row = tk.Frame(area, bg=ui.BG)
            row.pack(anchor="w")
            button = ui.Button(row, T("Check for updates"), app.find_update)
            button.set_disabled(update.kind == "searching")
            button.pack(side="left")
            self.update_lbl = self._text(row, {"searching": T("Checking …"), "latest": T("This is the latest version.")}.get(update.kind, update.text))
            self.update_lbl.pack(side="left", padx=(P(12), 0))
            return
        card = ui.Card(area)
        card.pack(fill="x")
        self._text(card.body, T("Version {version} is available", version=update.found.version), 14, ui.TEXT, title=True).pack(fill="x")
        for point in updater.whats_new(update.found):
            line = tk.Frame(card.body, bg=ui.CARD)
            line.pack(fill="x", pady=(P(4), 0))
            self._text(line, "•").pack(side="left", anchor="n", padx=(0, P(8)))
            lbl = self._text(line, point)
            lbl.pack(side="left", fill="x", expand=True)
            lbl.bind("<Configure>", lambda e, w=lbl: w.config(wraplength=max(1, e.width)))
        portable = not app.can_update()
        self.update_lbl = self._text(card.body, update.text or (
            T("This copy was not set up with the installer. You can find the installer and the portable ZIP on the project page.") if portable else
            T("Downloads {amount}, closes PDF-OCR briefly and opens it again. Your settings and modules stay.", amount=modules.amount(update.found.size))))
        self.update_lbl.pack(fill="x", pady=(P(12), 0))
        row = tk.Frame(card.body, bg=ui.CARD)
        row.pack(anchor="w", pady=(P(10), 0))
        if update.kind == "downloading":
            ui.Button(row, T("Cancel"), app.cancel_update).pack(side="left")
        elif not portable:
            ui.Button(row, T("Install") if update.kind == "ready" else T("Update now"), app.install_update if update.kind == "ready" else app.download_update,
                      kind="accent").pack(side="left")
        ui.Button(row, T("Go to project page"), lambda: self._open(update.found.page), kind="accent" if portable else "flat", icon_name="extern").pack(
            side="left", padx=(0 if portable else P(8), 0))
        card.body.bind("<Configure>", lambda e: [w.config(wraplength=max(1, e.width)) for w in card.body.winfo_children() if isinstance(w, tk.Label)])

    @staticmethod
    def _open(target):
        try:
            webbrowser.open(target) if isinstance(target, str) else os.startfile(target)
        except OSError:
            pass

    # ---------------------------------------------------------------- State
    def show_extras(self):
        """Formulas and handwriting are grey as long as the accuracy is not "Best" (missing modules can be turned on anyway)"""
        on = self.app.var_accuracy.get() == "best"
        for name in ("formulas", "vl", "hw"):
            if name in self.rows and name not in self.app.missing:
                switch, lbl = self.rows[name]
                switch.set_disabled(not on)
                lbl.config(fg=ui.TEXT if on else ui.TEXT3)

    def write_state(self, name):
        if name in self.state_labels:
            self.state_labels[name].config(text=self.app.download_state(name))
        self.write_module(name)
