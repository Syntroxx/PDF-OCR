"""Baut PDF-OCR: PDF-OCR_portable.zip (Programm mit PaddleOCR und Formeln, zum Entpacken) und PDF-OCR_Setup.exe (Installer).

Aufruf:  python build_portable.py [--nur-pruefwerkzeuge] [ZIP-Ziel]
Voraussetzungen auf dem Bau-Rechner: Python mit pyinstaller, pymupdf, opencv-python-headless, numpy, pikepdf und pillow, eine
Tesseract-Installation (C:\\Program Files\\Tesseract-OCR), Inno Setup 7 für den Installer (ISCC.exe im Suchpfad, in C:\\Program Files oder
aus der Umgebungsvariablen ISCC). Auf dem Zielrechner wird nichts davon gebraucht.

PaddleOCR (Genauigkeit "Maximal") kommt als eigener Ordner "paddle" neben die .exe, nicht in sie hinein: ein Python zum Mitnehmen mit den
Paketen der Umgebung "paddle" des Bau-Rechners (eingerichtet mit paddle_einrichten.cmd), den Erkennungsmodellen aus dessen PaddleX-Speicher
(%USERPROFILE%\\.paddlex, dort nach dem ersten Lauf mit "Maximal") und der Visual-C++-Laufzeit. Der Bau probiert das mit dem beigelegten
Python aus (leeres Benutzerprofil, kein Suchpfad, kein Netz) und bricht sonst ab. Qwen und PaddlePaddle für die Grafikkarte (Handschrift, 10 GB)
liegen nie bei; das Programm lädt sie auf dem Zielrechner (teile.py, grafikkarte_versionen.txt).

Der Installer (installer.iss) enthält das Programm ohne den Ordner "paddle" und lädt PaddleOCR und die Formeln als zwei ZIPs aus einem
GitHub-Release (teile_packen). teile.json nennt ihre Adressen und Prüfsummen. Ein Teil, der sich seit einem früheren Release nicht
geändert hat, behält dessen Adresse; ein geänderter muss mit zum Release hochgeladen werden, der Bau sagt es.
--nur-pruefwerkzeuge packt nur die Prüfwerkzeuge neu (PDF-OCR_test.zip neben dem ZIP-Ziel), ohne das Programm zu bauen.
Die fertige ZIP prüft test\\zip_pruefung.py, den Installer test\\installer_test.py.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import pefile

HERE = Path(__file__).resolve().parent
TESS_DIR = Path(r"C:\Program Files\Tesseract-OCR")
FRAKTUR_MODELLE = ("frak2021", "german_print", "deu_latf")   # wie engine.FRAKTUR_MODELLE (ohne engine zu laden)
VERSION = re.search(r'^__version__ = "(\d+\.\d+\.\d+)"', (HERE / "pdf_ocr.py").read_text(encoding="utf-8"),
                    re.M)[1]                                  # wie pdf_ocr.__version__ (ohne es zu laden)
NAME = "PDF-OCR"
SOURCES = ["pdf_ocr.py", "engine.py", "folienmodus.py", "paddle_leser.py", "vl_leser.py", "hs_leser.py", "schreiber.py", "teile.py", "aktualisieren.py", "lexicon.py",
           "sprache.py", "texte_en.py", "arbeiter.py", "vorschau.py", "einstellungen.py", "oberflaeche.py", "windrop.py", "build_portable.py", "installer.iss", "installer.png",
           "paddle_einrichten.cmd", "paddle_versionen.txt"]
RELEASES = "https://github.com/Syntroxx/PDF-OCR/releases/download/"
FORMEL_MODELLE = ("PP-FormulaNet_plus-L", "PP-DocLayout_plus-L")            # wie folienmodus.FORMEL_MODELLE
VL_MODELLE = ("PaddleOCR-VL-1.8", "PP-DocLayoutV4")    # für die Grafikkarte: nicht in die ZIP (siehe oben)
PADDLE_ENV = HERE / "paddle"                                  # PaddleOCR-Umgebung des Bau-Rechners (venv)
# Teile der Python-Installation, die der Lesedienst nicht braucht: Pakete der Installation (die Umgebung hat eigene),
# Selbsttests, IDLE, Tcl/Tk, der pip-Vorrat
STDLIB_OHNE = {"site-packages", "test", "idlelib", "tkinter", "turtledemo", "ensurepip"}
DLLS_OHNE = ("_test", "_ctypes_test", "_tkinter", "tcl8", "tk8", "xxlimited")
LAUFZEIT = re.compile(r"(vcruntime|msvcp|msvcr|vcomp|concrt|vccorlib)\d+\w*\.dll$")      # Visual-C++-Laufzeit

def strip_debug_sections(path):
    """Entfernt eingebettete DWARF-Debug-Abschnitte (MinGW-Builds) wie "strip --strip-debug".
    Diese Abschnitte stehen am Dateiende, sind als verwerfbar markiert und werden nie benutzt.
    Gibt die eingesparten Bytes zurück (0, wenn nichts sicher entfernt werden kann)."""
    pe = pefile.PE(str(path), fast_load=True)
    secs = pe.sections
    debug = [i for i, s in enumerate(secs)
             if s.Name.startswith(b"/") and s.Characteristics & 0x02000000]   # IMAGE_SCN_MEM_DISCARDABLE
    if not debug or debug != list(range(debug[0], len(secs))):
        return 0                                   # nur, wenn alle Debug-Abschnitte am Ende liegen
    keep = secs[:debug[0]]
    cut = min(s.PointerToRawData for s in secs[debug[0]:] if s.PointerToRawData)
    if any(s.PointerToRawData + s.SizeOfRawData > cut for s in keep):
        return 0
    align = pe.OPTIONAL_HEADER.SectionAlignment
    last = keep[-1]
    size_of_image = -(-(last.VirtualAddress + max(last.Misc_VirtualSize, last.SizeOfRawData)) // align) * align
    data = bytearray(pe.__data__[:cut])
    old = len(pe.__data__)
    pe.close()
    # Header anpassen: Abschnittsanzahl, Symboltabelle, Bildgröße; entfernte Abschnittsköpfe nullen
    e_lfanew = int.from_bytes(data[0x3C:0x40], "little")
    fh = e_lfanew + 4
    data[fh + 2:fh + 4] = len(keep).to_bytes(2, "little")             # NumberOfSections
    data[fh + 8:fh + 16] = bytes(8)                                    # PointerToSymbolTable, NumberOfSymbols
    opt = fh + 20
    data[opt + 56:opt + 60] = size_of_image.to_bytes(4, "little")       # SizeOfImage
    data[opt + 64:opt + 68] = bytes(4)                                 # CheckSum (für DLLs ohne Bedeutung)
    size_opt = int.from_bytes(data[fh + 16:fh + 18], "little")
    sec_table = opt + size_opt
    for i in range(len(keep), len(secs)):
        data[sec_table + 40 * i:sec_table + 40 * (i + 1)] = bytes(40)
    Path(path).write_bytes(data)
    return old - len(data)


def tesseract_output(tess_dir, image):
    env = dict(os.environ, TESSDATA_PREFIX=str(HERE / "tessdata"), OMP_THREAD_LIMIT="1",
               PATH=str(tess_dir) + os.pathsep + os.environ.get("SystemRoot", r"C:\Windows") + r"\System32")
    return subprocess.run([str(tess_dir / "tesseract.exe"), str(image), "stdout", "-l", "deu", "hocr"],
                          capture_output=True, env=env, cwd=str(tess_dir)).stdout


def importe(datei):
    """Namen (klein geschrieben) der DLLs, die ein Programm oder eine DLL lädt, auch verzögert."""
    pe = pefile.PE(str(datei), fast_load=True)
    pe.parse_data_directories(directories=[
        pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"],
        pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT"]])
    namen = {entry.dll.decode().lower() for attr in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT")
             for entry in getattr(pe, attr, [])}
    pe.close()
    return namen


def dll_closure(exe):
    """Alle DLLs aus dem Tesseract-Ordner, die tesseract.exe (indirekt) lädt."""
    local = {f.name.lower(): f for f in TESS_DIR.glob("*.dll")}
    need, todo = set(), [exe]
    while todo:
        for n in importe(todo.pop()):
            if n in local and n not in need:
                need.add(n)
                todo.append(local[n])
    return sorted(local[n] for n in need)


def laufzeit_dlls(ordner):
    """Die Visual-C++-Laufzeit, die Programme unter ordner laden und die dort fehlt (msvcp140.dll, vcomp140.dll …):
    auf dem Bau-Rechner findet Windows sie in System32, auf einem frischen Rechner fehlt sie dort.
    -> (Dateien aus System32 zum Beilegen, Namen sonstiger DLLs, die weder beiliegen noch in System32 stehen)"""
    sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    todo = [p for p in ordner.rglob("*") if p.suffix.lower() in (".pyd", ".dll", ".exe") and p.is_file()]
    da = {p.name.lower() for p in todo}
    holen, fehlt = {}, set()
    while todo:
        try:
            namen = importe(todo.pop())
        except pefile.PEFormatError:                   # heißt nur so, ist kein Programm
            continue
        for n in namen - da - set(holen):
            if n.startswith(("api-ms-", "ext-ms-")):   # Namen für Windows-Funktionen, keine Dateien
                continue
            if not (sys32 / n).is_file():
                fehlt.add(n)
            elif LAUFZEIT.match(n):
                holen[n] = sys32 / n
                todo.append(sys32 / n)
    return [holen[n] for n in sorted(holen)], sorted(fehlt)


# Übersetzt die Module, die der Lesedienst geladen hat, neu – so, dass Python sie ohne Blick auf die Quelldatei nimmt
# ("unchecked hash"): Die üblichen Fassungen gelten nur zur Änderungszeit ihrer Quelle, und die übersteht eine ZIP-Datei
# nicht genau (2-Sekunden-Raster, Zeitzone); Python übersetzte dann beim ersten Start alles noch einmal. Als Dateiname
# steht in den Modulen der Pfad ab dem Ordner "paddle" (nichts vom Bau-Rechner); beim Laden setzt Python den echten ein.
PYC_FEST = """
import pathlib, py_compile, sys
wurzel, n = pathlib.Path(sys.argv[1]), 0
for pyc in sorted(wurzel.rglob("__pycache__/*.pyc")):
    quelle = pyc.parent.parent / (pyc.name.split(".")[0] + ".py")
    if quelle.is_file():
        py_compile.compile(str(quelle), cfile=str(pyc), dfile=quelle.relative_to(wurzel).as_posix(), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        n += 1
    else:
        pyc.unlink()
print(n)
"""


def formelprobe(pfad):
    """Probebild für die Formelerkennung: ein Bruch mit Bruchstrich, wie ihn die Layout-Erkennung als Formel findet."""
    import pymupdf
    doc = pymupdf.open()
    p = doc.new_page(width=300, height=110)
    p.insert_text((10, 20), "Für alle x gilt:", fontsize=12, fontname="tiro")
    p.insert_text((95, 66), "y =", fontsize=16, fontname="tiro")
    p.insert_text((128, 52), "x² + 1", fontsize=16, fontname="tiro")
    p.draw_line((124, 60), (182, 60), width=0.9)
    p.insert_text((128, 80), "2x - 3", fontsize=16, fontname="tiro")
    p.get_pixmap(dpi=300).save(str(pfad))


def leserprobe(python, leser, bild, formelbild, tmp):
    """Startet den Lesedienst des Folienmodus mit dem beigelegten Python so wie das Programm (folienmodus.PaddleDienst)
    und lässt ihn eine Textzeile (bild) und eine Formel (formelbild) lesen – abgeschirmt vom Bau-Rechner: leeres
    Benutzerprofil, im Suchpfad nur Windows, kein Netz (Proxy ins Leere). Was dem Ordner fehlt, fällt so hier auf und
    nicht erst auf dem Zielrechner. Die Formel gehört dazu, weil die Formelerkennung manche Module (ftfy, wcwidth,
    Codepages) erst beim Lesen der ersten Formel lädt: Nur was die Probe lädt, übersetzt PYC_FEST fest.
    -> (gelesener Text, gelesene Formeln, Sekunden); bricht den Bau ab, wenn der Dienst nicht startet, keine Zeile oder
    keine Formel liest."""
    tmp.mkdir(parents=True, exist_ok=True)
    windows = os.environ.get("SystemRoot", r"C:\Windows")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith((
        "PYTHON", "PADDLE", "PDF_OCR", "HF_", "HUGGINGFACE", "MODELSCOPE", "CONDA", "VIRTUAL_ENV", "OMP_", "KMP_", "MKL_",
        "HOME", "NO_PROXY"))}
    env.update({"PATH": windows + r"\System32;" + windows, "TEMP": str(tmp), "TMP": str(tmp), "USERPROFILE": str(tmp),
                "APPDATA": str(tmp), "LOCALAPPDATA": str(tmp), "HTTP_PROXY": "http://127.0.0.1:9",
                "HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9",
                # wie folienmodus.PaddleDienst._start
                "PADDLE_PDX_CACHE_HOME": str(python.parent / "modelle"), "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK": "True",
                "OMP_WAIT_POLICY": "PASSIVE"})
    start = time.perf_counter()
    try:
        anfragen = "".join(json.dumps(a) + "\n" for a in ({"bild": str(bild)}, {"formeln": str(formelbild)}))
        lauf = subprocess.run([str(python), "-I", "-X", "utf8", str(leser)], input=anfragen,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                              cwd=str(tmp), timeout=900)
        antworten = [json.loads(z) for z in lauf.stdout.splitlines() if z.strip()]
        meldungen = lauf.stderr
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        antworten, meldungen = [], str(e)
    vollstaendig = len(antworten) == 3 and antworten[0].get("bereit")
    zeilen = antworten[1].get("zeilen") if vollstaendig else None
    formeln = antworten[2].get("formeln") if vollstaendig else None
    if not zeilen or not formeln:
        sys.exit("Der beigelegte Lesedienst (PaddleOCR) startet nicht oder liest Zeile oder Formel nicht:\n"
                 + "\n".join(str(a) for a in antworten) + "\n" + meldungen[-3000:])
    return " ".join(z[0] for z in zeilen), " ".join(f[0] for f in formeln), time.perf_counter() - start


def paddle_beilegen(app, work, bild):
    """Legt PaddleOCR als Ordner "paddle" in den Programmordner app – fertig zum Benutzen, ohne Einrichtung:
      python.exe, DLLs, Lib   die Python-Installation, aus der die Umgebung des Bau-Rechners erzeugt wurde (pyvenv.cfg),
                              ohne STDLIB_OHNE; findet ihre Bibliothek neben sich und läuft deshalb von jedem Ort
      python3xx._pth          macht dieses Python unabhängig vom Rechner: keine Umgebungsvariablen (PYTHONPATH,
                              PYTHONHOME), keine Registry, keine Pakete aus dem Benutzerprofil
      Lib\\site-packages       die Pakete der Umgebung (paddlepaddle, paddleocr und alles, wovon sie abhängen)
      modelle                 der PaddleX-Speicher mit den Erkennungsmodellen (folienmodus zeigt PaddleX dorthin)
      msvcp140.dll …          Visual-C++-Laufzeit neben python.exe, wo Windows sie vor System32 findet
    bild: Probebild für den Lesedienst. -> Angaben für die Anleitungen"""
    cfg = dict((k.strip(), v.strip()) for k, v in (z.split("=", 1) for z in
               (PADDLE_ENV / "pyvenv.cfg").read_text(encoding="utf-8").splitlines() if "=" in z))
    basis, ziel = Path(cfg["home"]), app / "paddle"
    pakete = PADDLE_ENV / "Lib" / "site-packages"
    kern = [p for p in basis.glob("python3*.dll") if p.stem != "python3"]
    if not (basis / "python.exe").is_file() or len(kern) != 1 or not pakete.is_dir():
        sys.exit(f"PaddleOCR-Umgebung unvollständig: {PADDLE_ENV} (Python dazu: {basis})")
    speicher = Path(os.environ.get("PADDLE_PDX_CACHE_HOME") or Path.home() / ".paddlex") / "official_models"
    modelle = sorted(p for p in speicher.iterdir()
                     if p.is_dir() and p.name not in VL_MODELLE) if speicher.is_dir() else []
    if not modelle:
        sys.exit(f"Keine PaddleOCR-Modelle in {speicher} – einmal eine Datei im Folienmodus lesen, dann stehen sie dort.")

    print("PaddleOCR beilegen: Python", cfg.get("version", "?"), "aus", basis)
    ziel.mkdir()
    for f in [basis / "python.exe", basis / "python3.dll", basis / "LICENSE.txt", *kern, *basis.glob("vcruntime140*.dll")]:
        shutil.copy2(f, ziel)
    shutil.copytree(basis / "DLLs", ziel / "DLLs",
                    ignore=lambda _, namen: [n for n in namen if n.lower().startswith(DLLS_OHNE) or n.endswith(".ico")])
    shutil.copytree(basis / "Lib", ziel / "Lib", ignore=lambda ordner, namen: [
        n for n in namen if n == "__pycache__" or (Path(ordner) == basis / "Lib" and n in STDLIB_OHNE)])
    shutil.copytree(pakete, ziel / "Lib" / "site-packages", ignore=shutil.ignore_patterns("__pycache__"))
    (ziel / f"{kern[0].stem}._pth").write_text("DLLs\nLib\nLib\\site-packages\nimport site\n", encoding="ascii")
    for m in modelle:                                  # ohne die Download-Vermerke von huggingface_hub
        shutil.copytree(m, ziel / "modelle" / "official_models" / m.name,
                        ignore=shutil.ignore_patterns(".cache", ".gitattributes"))
    # PaddleX legt diesen Ordner beim Start an (und beim ersten Probelauf unten "func_ret" und "locks"); liegen sie schon
    # da, muss der Folienmodus im Programmordner nichts mehr anlegen (zip_pruefung.py: Ordner nach Läufen unverändert)
    (ziel / "modelle" / "temp").mkdir()
    laufzeit, fremd = laufzeit_dlls(ziel)
    for dll in laufzeit:
        shutil.copy2(dll, ziel)
    print("  Laufzeit beigelegt:", ", ".join(d.name for d in laufzeit) or "keine")
    if fremd:
        print("  Hinweis: weder beigelegt noch in System32:", ", ".join(fremd))

    python, leser, formelbild = ziel / "python.exe", app / "quellcode" / "paddle_leser.py", work / "formelprobe.png"
    formelprobe(formelbild)
    # erster Start: Python übersetzt die Module
    text, formel, dauer = leserprobe(python, leser, bild, formelbild, work / "probe1")
    fest = subprocess.run([str(python), "-B", "-c", PYC_FEST, str(ziel)], check=True, capture_output=True, text=True)
    vorher = {p for p in ziel.rglob("*")}
    text2, formel2, dauer2 = leserprobe(python, leser, bild, formelbild, work / "probe2")  # wie auf dem Zielrechner
    neu = sorted(str(p.relative_to(ziel)) for p in set(ziel.rglob("*")) - vorher)
    if text2 != text or formel2 != formel or neu:
        sys.exit(f"Der beigelegte Lesedienst läuft nicht stabil: {text!r} / {text2!r}, Formel {formel!r} / {formel2!r}; "
                 f"neue Dateien: {neu[:10]}")
    print(f"  Lesedienst gelesen: {text!r}, Formel {formel!r}  (Start und Lesung {dauer:.0f} s, mit "
          f"{fest.stdout.strip()} übersetzten Modulen {dauer2:.0f} s)")

    def version(paket):
        return next((d.name[len(paket) + 1:-len(".dist-info")]
                     for d in (ziel / "Lib" / "site-packages").glob(f"{paket}-*.dist-info")), "?")
    return {"@PYTHON@": cfg.get("version", "3"), "@PADDLEOCR@": version("paddleocr"),
            "@PADDLEPADDLE@": version("paddlepaddle"), "@MODELLE@": ", ".join(m.name for m in modelle),
            "@LAUFZEIT@": ", ".join(d.name for d in [*laufzeit, *sorted(ziel.glob("vcruntime140*.dll"))]),
            "@PADDLE_GB@": f"{sum(p.stat().st_size for p in ziel.rglob('*') if p.is_file()) / 2**30:.1f}".replace(".", ",")}


def feste_zip(ziel, app, pfade):
    """ZIP mit fester Zeit und Reihenfolge: gleicher Inhalt ergibt Byte für Byte dieselbe Datei, also dieselbe Prüfsumme"""
    with zipfile.ZipFile(ziel, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(pfade, key=lambda p: p.relative_to(app).as_posix()):
            i = zipfile.ZipInfo(p.relative_to(app).as_posix() + ("/" if p.is_dir() else ""), (2026, 1, 1, 0, 0, 0))
            i.compress_type, i.external_attr = zipfile.ZIP_DEFLATED, 0x10 if p.is_dir() else 0x20
            if p.is_dir():
                z.writestr(i, b"")
            else:
                with open(p, "rb") as quelle, z.open(i, "w") as f:
                    shutil.copyfileobj(quelle, f, 1 << 20)


def inhalt(ordner):
    """Alle Dateien und leeren Ordner darin"""
    return [p for p in ordner.rglob("*") if p.is_file() or not any(p.iterdir())]


def teile_packen(app, zip_target):
    """Folienmodus und Formeln einzeln, für teile.py: je eine ZIP neben zip_target und teile.json mit Adresse und Prüfsumme (im
    Programmordner app und, für den nächsten Bau, hier). -> Inhalt von teile.json"""
    modelle = app / "paddle" / "modelle" / "official_models"
    formeln = [p for p in inhalt(app / "paddle") if p.relative_to(app / "paddle").parts[:2] == ("modelle", "official_models")
               and p.relative_to(modelle).parts[0] in FORMEL_MODELLE]
    folien = sorted(set(inhalt(app / "paddle")) - set(formeln))
    bekannt = json.loads((HERE / "teile.json").read_text(encoding="utf-8")) if (HERE / "teile.json").is_file() else {}
    neu = {}
    for name, pfade in (("folien", folien), ("formeln", formeln)):
        ziel = zip_target.with_name(f"{NAME}_teil_{name}.zip")
        feste_zip(ziel, app, pfade)
        with open(ziel, "rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        alt = bekannt.get(name, {})
        gleich = alt.get("sha256") == sha
        neu[name] = {"url": alt["url"] if gleich else f"{RELEASES}v{VERSION}/{ziel.name}", "groesse": ziel.stat().st_size, "sha256": sha,
                     "platz": sum(p.stat().st_size for p in pfade if p.is_file())}
        print(f"Teil {name}: {ziel.stat().st_size / 1e6:.0f} MB, {len(pfade)} Einträge, "
              + ("unverändert, Adresse bleibt " if gleich else "neu, zum Release hochladen: ") + neu[name]["url"])
    (HERE / "teile.json").write_text(json.dumps(neu, indent=1) + "\n", encoding="utf-8", newline="\n")
    shutil.copy2(HERE / "teile.json", app)
    return neu


def installer(app, zip_target, plan, laengster):
    """PDF-OCR_Setup.exe neben zip_target: das Programm ohne den Ordner "paddle"; plan: Angaben zu den beiden Teilen (teile.json)"""
    kandidaten = [os.environ.get("ISCC"), shutil.which("ISCC"), *(Path(os.environ[p]) / "Inno Setup 7" / "ISCC.exe" for p in
                                                                  ("ProgramFiles", "ProgramFiles(x86)") if p in os.environ)]
    iscc = next((k for k in kandidaten if k and Path(k).is_file()), None)
    if not iscc:
        sys.exit("Inno Setup 7 fehlt (ISCC.exe, siehe oben): die ZIP ist fertig, der Installer nicht gebaut")
    werte = {"Version": VERSION, "Quelle": app, "Ziel": zip_target.parent, "Pfad": laengster, "Bild": HERE / "installer.png"}
    for name, k in plan.items():
        n = name.capitalize()
        werte |= {f"{n}Url": k["url"], f"{n}Groesse": k["platz"], f"{n}Sha": k["sha256"], f"{n}MB": round(k["groesse"] / 1e6)}
    subprocess.run([str(iscc), "/Qp", *(f"/D{k}={v}" for k, v in werte.items()), str(HERE / "installer.iss")], check=True)
    setup = zip_target.with_name(f"{NAME}_Setup.exe")
    print(f"Installer: {setup}  ({setup.stat().st_size / 1e6:.0f} MB)")


def main():
    schalter = [a for a in sys.argv[1:] if a.startswith("--")]
    ziele = [a for a in sys.argv[1:] if not a.startswith("--")]
    if set(schalter) - {"--nur-pruefwerkzeuge"} or len(ziele) > 1:
        sys.exit(__doc__)
    zip_target = Path(ziele[0]) if ziele else HERE.parent / f"{NAME}_portable.zip"
    if "--nur-pruefwerkzeuge" in schalter:
        return pruefwerkzeuge_packen(zip_target)
    if not (PADDLE_ENV / "pyvenv.cfg").is_file():
        sys.exit(f"Die PaddleOCR-Umgebung {PADDLE_ENV} fehlt (paddle_einrichten.cmd richtet sie ein).")
    work = Path(tempfile.mkdtemp(prefix="pdf-ocr-build-"))
    print("Baue in", work)
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
                    "--name", NAME, "--icon", str(HERE / "pdf-ocr.ico"),
                    "--distpath", str(work / "dist"), "--workpath", str(work / "build"),
                    "--specpath", str(work), "--exclude-module", "ocrmypdf",
                    "--exclude-module", "matplotlib", "--exclude-module", "IPython",
                    str(HERE / "pdf_ocr.py")], check=True)
    app = work / "dist" / NAME
    # Stammzertifikate für teile.py (ein frisches Windows hat noch nicht alle)
    zertifikate = PADDLE_ENV / "Lib" / "site-packages" / "certifi" / "cacert.pem"
    if zertifikate.is_file():
        shutil.copy2(zertifikate, app / "_internal")

    # Tesseract (nur das Programm und die benötigten DLLs)
    tdir = app / "tesseract"
    tdir.mkdir()
    shutil.copy2(TESS_DIR / "tesseract.exe", tdir)
    for dll in dll_closure(TESS_DIR / "tesseract.exe"):
        shutil.copy2(dll, tdir)
    # Debug-Abschnitte entfernen und prüfen, dass Tesseract danach exakt gleich erkennt
    probe = work / "probe.png"
    import pymupdf
    page = pymupdf.open()
    p = page.new_page(width=300, height=80)
    p.insert_text((10, 45), "Prüfung: Größe 12,50 € – Straße", fontsize=16)
    p.get_pixmap(dpi=300).save(str(probe))
    before = tesseract_output(tdir, probe)
    backup = work / "tess_backup"
    shutil.copytree(tdir, backup)
    saved = sum(strip_debug_sections(f) for f in sorted(tdir.glob("*.dll")) + [tdir / "tesseract.exe"])
    if saved and tesseract_output(tdir, probe) == before and before:
        print(f"Debug-Abschnitte entfernt: {saved / 2**20:.0f} MB gespart, Erkennung unverändert")
    else:
        print("Debug-Abschnitte NICHT entfernt (Ergebnis wich ab) – Originaldateien bleiben")
        shutil.rmtree(tdir)
        shutil.copytree(backup, tdir)
    for doc in ("LICENSE", "AUTHORS", "README.md"):
        if (TESS_DIR / "doc" / doc).exists():
            shutil.copy2(TESS_DIR / "doc" / doc, tdir)

    # OpenCV-Videomodul wird nicht gebraucht
    for f in (app / "_internal" / "cv2").glob("opencv_videoio_ffmpeg*.dll"):
        f.unlink()

    # Sprachdaten, Konfiguration, Wortlisten, Schrift, Symbol
    td = app / "tessdata"
    td.mkdir()
    for f in ("deu.traineddata", "osd.traineddata"):
        shutil.copy2(HERE / "tessdata" / f, td)
    # Fraktur: genau das Modell, das die Erkennung nehmen würde (erstes vorhandene aus FRAKTUR_MODELLE)
    fraktur = next((m for m in FRAKTUR_MODELLE if (HERE / "tessdata" / f"{m}.traineddata").exists()), None)
    if fraktur:
        shutil.copy2(HERE / "tessdata" / f"{fraktur}.traineddata", td)
    print("Fraktur-Modell:", fraktur or "keines")
    # Schnell-Modus: ganzzahlige Fassung desselben Modells (combine_tessdata -c macht daraus int8-Gewichte)
    shutil.copy2(HERE / "tessdata" / "deu.traineddata", td / "deu_int.traineddata")
    subprocess.run([str(TESS_DIR / "combine_tessdata.exe"), "-c", str(td / "deu_int.traineddata")],
                   check=True, capture_output=True)
    for sub in ("configs", "tessconfigs"):
        shutil.copytree(HERE / "tessdata" / sub, td / sub)
    shutil.copytree(HERE / "wordlists", app / "wordlists")
    for f in ("glyphless.ttf", "pdf-ocr.ico"):
        shutil.copy2(HERE / f, app)
    (app / "quellcode").mkdir()
    for f in SOURCES:
        shutil.copy2(HERE / f, app / "quellcode")

    shutil.copy2(HERE / "grafikkarte_versionen.txt", app)
    werte = paddle_beilegen(app, work, probe)
    plan = teile_packen(app, zip_target)
    dateien = [p for p in app.rglob("*") if p.is_file()]
    size = sum(p.stat().st_size for p in dateien)
    laengster = max(len(str(p.relative_to(app))) for p in dateien)
    werte |= {"@VERSION@": VERSION, "@PFAD@": str(laengster), "@FOLIEN_LADEN@": f"{plan['folien']['groesse'] / 1e6:.0f} MB",
              "@FORMELN_LADEN@": f"{plan['formeln']['groesse'] / 1e6:.0f} MB"}
    for name in ("LIESMICH.txt", "README.txt", "LICENSES.txt"):
        text = (HERE / "docs" / name).read_text(encoding="utf-8")
        for platzhalter, wert in werte.items():
            text = text.replace(platzhalter, wert)
        if rest := re.findall(r"@[A-Z_]+@", text):
            sys.exit(f"{name}: Platzhalter nicht ersetzt: {sorted(set(rest))}")
        (app / name).write_text(text, encoding="utf-8-sig", newline="\r\n")

    # ZIP (auch leere Ordner: paddle\modelle\temp)
    if zip_target.exists():
        zip_target.unlink()
    with zipfile.ZipFile(zip_target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(app.rglob("*")):
            if p.is_file() or not any(p.iterdir()):
                z.write(p, Path(NAME) / p.relative_to(app))
    print(f"Fertig: {zip_target}  ({zip_target.stat().st_size / 2**20:.0f} MB gepackt, "
          f"{size / 2**20:.0f} MB entpackt, {len(dateien) + 3} Dateien, längster Pfad im Ordner {laengster} Zeichen)")
    installer(app, zip_target, plan, laengster)
    pruefwerkzeuge_packen(zip_target)
    print("Ordner:", app)


def pruefwerkzeuge_packen(zip_target):
    """Die Prüfwerkzeuge als eigene ZIP neben zip_target (nicht Teil des Programms): entpackt als Ordner "test" neben
    PDF-OCR.exe."""
    test_zip = zip_target.with_name(zip_target.stem.split("_portable")[0] + "_test.zip")
    tests = sorted(f for f in (HERE / "test").iterdir()
                   if f.suffix in (".py", ".json") or f.name in ("LIESMICH.txt", "messungen.jsonl", "wahrheit_regeln.txt"))
    with zipfile.ZipFile(test_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in tests:
            z.write(f, Path("test") / f.name)
    print(f"Prüfwerkzeuge: {test_zip}  ({len(tests)} Dateien)")


if __name__ == "__main__":
    main()
