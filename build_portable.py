"""Builds PDF-OCR: PDF-OCR_portable.zip (the program with PaddleOCR and formulas, just unpack it) and PDF-OCR_Setup.exe (installer).

Usage:  python build_portable.py [--download-parts | --test-tools-only] [ZIP target]
Needed on the build machine: Python 3.12 with the packages from build_requirements.txt (pinned versions with checksums), Tesseract 5.5.6
(installed in C:\\Program Files\\Tesseract-OCR, or the folder named by the environment variable TESSERACT_DIR), Inno Setup 7 for the installer (ISCC.exe named by the environment variable ISCC, in
C:\\Program Files or on the search path). The target machine needs none of this.

PaddleOCR (accuracy "Best") goes into its own folder "paddle" next to the .exe, not into it: a portable Python with the packages of the
build machine's environment "paddle" (set up with setup_paddle.cmd), the recognition models from its PaddleX cache
(%USERPROFILE%\\.paddlex, filled by the first run with "Best") and the Visual C++ runtime. The build tries this out with the bundled Python
(empty user profile, no search path, no network) and stops if it fails. Qwen and PaddlePaddle for the graphics card (handwriting, 10 GB) are
never bundled; the program downloads them on the target machine (modules.py, gpu_requirements.txt).

The installer (installer.iss) contains the program without the folder "paddle" and downloads PaddleOCR and the formulas as two ZIPs from a
GitHub release (pack_parts). modules.json holds their addresses and checksums. A part that has not changed since an earlier release keeps that
address; a changed one has to be uploaded with the release, the build says so.
--download-parts does not put the folder "paddle" together but downloads the two parts from there and verifies their checksums. This needs
neither the environment "paddle" nor models, and the ZIP contains the same files. GitHub builds this way (.github/workflows/build.yml).
--test-tools-only just packs the test tools again (PDF-OCR_test.zip next to the ZIP target), without building the program.
The finished ZIP is checked by test\\zip_pruefung.py, the installer by test\\installer_test.py.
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
TESS_DIR = Path(os.environ.get("TESSERACT_DIR") or r"C:\Program Files\Tesseract-OCR")
FRAKTUR_MODELS = ("frak2021", "german_print", "deu_latf")   # as in engine.py (without loading it)
VERSION = re.search(r'^__version__ = "(\d+\.\d+\.\d+)"', (HERE / "pdf_ocr.py").read_text(encoding="utf-8"),
                    re.M)[1]                                  # as pdf_ocr.__version__ (without loading it)
NAME = "PDF-OCR"
SOURCES = ["pdf_ocr.py", "engine.py", "readers.py", "paddle_reader.py", "vl_reader.py", "hw_reader.py", "transcriber.py", "modules.py", "updater.py", "lexicon.py", "word_order.py", "old_script.py",
           "language.py", "texts_de.py", "worker.py", "preview.py", "settings_view.py", "widgets.py", "windrop.py", "build_portable.py", "installer.iss", "installer.png",
           "setup_paddle.cmd", "paddle_requirements.txt", "build_requirements.txt"]
RELEASES = "https://github.com/Syntroxx/PDF-OCR/releases/download/"
FORMULA_MODELS = ("PP-FormulaNet_plus-L", "PP-DocLayout_plus-L")            # as in readers.py
VL_MODELS = ("PaddleOCR-VL-1.8", "PP-DocLayoutV4")    # for the graphics card: not in the ZIP (see above)
PADDLE_ENV = HERE / "paddle"                                  # PaddleOCR environment of the build machine (venv)
# Parts of the Python installation the reader does not need: packages of the installation (the environment has its own),
# self-tests, IDLE, Tcl/Tk, the pip bundle
STDLIB_WITHOUT = {"site-packages", "test", "idlelib", "tkinter", "turtledemo", "ensurepip"}
DLLS_WITHOUT = ("_test", "_ctypes_test", "_tkinter", "tcl8", "tk8", "xxlimited")
RUNTIME = re.compile(r"(vcruntime|msvcp|msvcr|vcomp|concrt|vccorlib)\d+\w*\.dll$")      # Visual C++ runtime


def version_info(target):
    """Writes to target what Windows shows for PDF-OCR.exe under Properties → Details"""
    number = (*map(int, VERSION.split(".")), 0)
    fields = {"CompanyName": "Syntroxx", "FileDescription": NAME, "FileVersion": VERSION, "InternalName": NAME, "LegalCopyright": "Syntroxx, GNU AGPL-3.0",
              "OriginalFilename": f"{NAME}.exe", "ProductName": NAME, "ProductVersion": VERSION}
    target.write_text(f"VSVersionInfo(ffi=FixedFileInfo(filevers={number}, prodvers={number}, mask=0x3f, flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)),\n"
                      f"  kids=[StringFileInfo([StringTable('040904B0', [{', '.join(f'StringStruct({k!r}, {v!r})' for k, v in fields.items())}])]),\n"
                      "        VarFileInfo([VarStruct('Translation', [0x0409, 1200])])])\n", encoding="utf-8")
    return target


def strip_debug_sections(path):
    """Removes embedded DWARF debug sections (MinGW builds) like "strip --strip-debug".
    These sections are at the end of the file, marked as discardable and never used.
    Returns the number of bytes saved (0 if nothing can be removed safely)."""
    pe = pefile.PE(str(path), fast_load=True)
    secs = pe.sections
    debug = [i for i, s in enumerate(secs)
             if s.Name.startswith(b"/") and s.Characteristics & 0x02000000]   # IMAGE_SCN_MEM_DISCARDABLE
    if not debug or debug != list(range(debug[0], len(secs))):
        return 0                                   # only if all debug sections are at the end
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
    # Adjust the header: number of sections, symbol table, image size; clear the removed section headers
    e_lfanew = int.from_bytes(data[0x3C:0x40], "little")
    fh = e_lfanew + 4
    data[fh + 2:fh + 4] = len(keep).to_bytes(2, "little")             # NumberOfSections
    data[fh + 8:fh + 16] = bytes(8)                                    # PointerToSymbolTable, NumberOfSymbols
    opt = fh + 20
    data[opt + 56:opt + 60] = size_of_image.to_bytes(4, "little")       # SizeOfImage
    data[opt + 64:opt + 68] = bytes(4)                                 # CheckSum (irrelevant for DLLs)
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


def imported_dlls(file):
    """Names (lower case) of the DLLs a program or DLL loads, including delayed imports."""
    pe = pefile.PE(str(file), fast_load=True)
    pe.parse_data_directories(directories=[
        pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"],
        pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT"]])
    names = {entry.dll.decode().lower() for attr in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT")
             for entry in getattr(pe, attr, [])}
    pe.close()
    return names


def dll_closure(exe):
    """All DLLs from the Tesseract folder that tesseract.exe loads, directly or indirectly."""
    local = {f.name.lower(): f for f in TESS_DIR.glob("*.dll")}
    need, todo = set(), [exe]
    while todo:
        for n in imported_dlls(todo.pop()):
            if n in local and n not in need:
                need.add(n)
                todo.append(local[n])
    return sorted(local[n] for n in need)


def runtime_dlls(folder):
    """The Visual C++ runtime that programs below folder load and that is missing there (msvcp140.dll, vcomp140.dll …):
    on the build machine Windows finds it in System32, on a fresh machine it is not there.
    -> (files from System32 to bundle, names of other DLLs that are neither bundled nor in System32)"""
    sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    todo = [p for p in folder.rglob("*") if p.suffix.lower() in (".pyd", ".dll", ".exe") and p.is_file()]
    present = {p.name.lower() for p in todo}
    bundle, missing = {}, set()
    while todo:
        try:
            names = imported_dlls(todo.pop())
        except pefile.PEFormatError:                   # only named like one, not a program
            continue
        for n in names - present - set(bundle):
            if n.startswith(("api-ms-", "ext-ms-")):   # names of Windows functions, not files
                continue
            if not (sys32 / n).is_file():
                missing.add(n)
            elif RUNTIME.match(n):
                bundle[n] = sys32 / n
                todo.append(sys32 / n)
    return [bundle[n] for n in sorted(bundle)], sorted(missing)


# Compiles the modules the reader has loaded again, in a way that lets Python use them without looking at the source file ("unchecked hash"):
# the usual versions are only valid for the modification time of their source, and a ZIP file does not preserve that exactly (2-second steps,
# time zone); Python would then compile everything again at the first start. The modules carry the path from the folder "paddle" on as their
# file name (nothing from the build machine); Python puts in the real one when it loads them.
FIX_PYC = """
import pathlib, py_compile, sys
root, n = pathlib.Path(sys.argv[1]), 0
for pyc in sorted(root.rglob("__pycache__/*.pyc")):
    source = pyc.parent.parent / (pyc.name.split(".")[0] + ".py")
    if source.is_file():
        py_compile.compile(str(source), cfile=str(pyc), dfile=source.relative_to(root).as_posix(), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
        n += 1
    else:
        pyc.unlink()
print(n)
"""


def formula_sample(path):
    """Sample image for the formula recognition: a fraction with a fraction bar, which the layout detection finds as a formula."""
    import pymupdf
    doc = pymupdf.open()
    p = doc.new_page(width=300, height=110)
    p.insert_text((10, 20), "Für alle x gilt:", fontsize=12, fontname="tiro")
    p.insert_text((95, 66), "y =", fontsize=16, fontname="tiro")
    p.insert_text((128, 52), "x² + 1", fontsize=16, fontname="tiro")
    p.draw_line((124, 60), (182, 60), width=0.9)
    p.insert_text((128, 80), "2x - 3", fontsize=16, fontname="tiro")
    p.get_pixmap(dpi=300).save(str(path))


def try_reader(python, reader, image, formula_image, tmp):
    """Starts the PaddleOCR reader with the bundled Python the way the program does (readers.PaddleService) and lets it read a line of text
    (image) and a formula (formula_image), shielded from the build machine: empty user profile, only Windows on the search path, no network
    (proxy to nowhere). Whatever the folder lacks shows up here and not on the target machine. The formula is part of it because the formula
    recognition loads some modules (ftfy, wcwidth, code pages) only when it reads the first one: FIX_PYC only fixes what this trial loads.
    -> (text read, formulas read, seconds); stops the build if the reader does not start or reads no line or no formula."""
    tmp.mkdir(parents=True, exist_ok=True)
    windows = os.environ.get("SystemRoot", r"C:\Windows")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith((
        "PYTHON", "PADDLE", "PDF_OCR", "HF_", "HUGGINGFACE", "MODELSCOPE", "CONDA", "VIRTUAL_ENV", "OMP_", "KMP_", "MKL_",
        "HOME", "NO_PROXY"))}
    env.update({"PATH": windows + r"\System32;" + windows, "TEMP": str(tmp), "TMP": str(tmp), "USERPROFILE": str(tmp),
                "APPDATA": str(tmp), "LOCALAPPDATA": str(tmp), "HTTP_PROXY": "http://127.0.0.1:9",
                "HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9",
                # as in readers.PaddleService._start
                "PADDLE_PDX_CACHE_HOME": str(python.parent / "modelle"), "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK": "True",
                "OMP_WAIT_POLICY": "PASSIVE"})
    start = time.perf_counter()
    try:
        requests = "".join(json.dumps(a) + "\n" for a in ({"image": str(image)}, {"formulas": str(formula_image)}))
        run = subprocess.run([str(python), "-I", "-X", "utf8", str(reader)], input=requests,
                             capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                             cwd=str(tmp), timeout=900)
        answers = [json.loads(z) for z in run.stdout.splitlines() if z.strip()]
        messages = run.stderr
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        answers, messages = [], str(e)
    complete = len(answers) == 3 and answers[0].get("ready")
    lines = answers[1].get("lines") if complete else None
    formulas = answers[2].get("formulas") if complete else None
    if not lines or not formulas:
        sys.exit("The bundled reader (PaddleOCR) does not start or does not read the line or the formula:\n"
                 + "\n".join(str(a) for a in answers) + "\n" + messages[-3000:])
    return " ".join(z[0] for z in lines), " ".join(f[0] for f in formulas), time.perf_counter() - start


def bundle_paddle(app, work, image):
    """Puts PaddleOCR into the program folder app as the folder "paddle", ready to use without any setup:
      python.exe, DLLs, Lib   the Python installation the build machine's environment was created from (pyvenv.cfg), without
                              STDLIB_WITHOUT; it finds its library next to itself and therefore runs from anywhere
      python3xx._pth          makes this Python independent of the machine: no environment variables (PYTHONPATH, PYTHONHOME),
                              no registry, no packages from the user profile
      Lib\\site-packages       the packages of the environment (paddlepaddle, paddleocr and everything they depend on)
      modelle                 the PaddleX cache with the recognition models (readers.py points PaddleX there)
      msvcp140.dll …          Visual C++ runtime next to python.exe, where Windows finds it before System32
    image: sample image for the reader."""
    cfg = dict((k.strip(), v.strip()) for k, v in (z.split("=", 1) for z in
               (PADDLE_ENV / "pyvenv.cfg").read_text(encoding="utf-8").splitlines() if "=" in z))
    base, target = Path(cfg["home"]), app / "paddle"
    packages = PADDLE_ENV / "Lib" / "site-packages"
    core = [p for p in base.glob("python3*.dll") if p.stem != "python3"]
    if not (base / "python.exe").is_file() or len(core) != 1 or not packages.is_dir():
        sys.exit(f"PaddleOCR environment incomplete: {PADDLE_ENV} (its Python: {base})")
    cache = Path(os.environ.get("PADDLE_PDX_CACHE_HOME") or Path.home() / ".paddlex") / "official_models"
    models = sorted(p for p in cache.iterdir() if p.is_dir() and p.name not in VL_MODELS) if cache.is_dir() else []
    if not models:
        sys.exit(f'No PaddleOCR models in {cache}: read one file with accuracy "Best", then they are there.')

    print("Bundling PaddleOCR: Python", cfg.get("version", "?"), "from", base)
    target.mkdir()
    for f in [base / "python.exe", base / "python3.dll", base / "LICENSE.txt", *core, *base.glob("vcruntime140*.dll")]:
        shutil.copy2(f, target)
    shutil.copytree(base / "DLLs", target / "DLLs",
                    ignore=lambda _, names: [n for n in names if n.lower().startswith(DLLS_WITHOUT) or n.endswith(".ico")])
    shutil.copytree(base / "Lib", target / "Lib", ignore=lambda folder, names: [
        n for n in names if n == "__pycache__" or (Path(folder) == base / "Lib" and n in STDLIB_WITHOUT)])
    shutil.copytree(packages, target / "Lib" / "site-packages", ignore=shutil.ignore_patterns("__pycache__"))
    (target / f"{core[0].stem}._pth").write_text("DLLs\nLib\nLib\\site-packages\nimport site\n", encoding="ascii")
    for m in models:                                   # without the download notes of huggingface_hub
        shutil.copytree(m, target / "modelle" / "official_models" / m.name,
                        ignore=shutil.ignore_patterns(".cache", ".gitattributes"))
    # PaddleX creates this folder when it starts (and "func_ret" and "locks" during the first trial below); if they are already there, the
    # program folder stays unchanged when PaddleOCR reads (zip_pruefung.py checks this)
    (target / "modelle" / "temp").mkdir()
    runtime, unknown = runtime_dlls(target)
    for dll in runtime:
        shutil.copy2(dll, target)
    print("  Bundled runtime:", ", ".join(d.name for d in runtime) or "none")
    if unknown:
        print("  Note: neither bundled nor in System32:", ", ".join(unknown))

    python, reader, formula_image = target / "python.exe", app / "source" / "paddle_reader.py", work / "formula.png"
    formula_sample(formula_image)
    # first start: Python compiles the modules
    text, formula, seconds = try_reader(python, reader, image, formula_image, work / "trial1")
    fixed = subprocess.run([str(python), "-B", "-c", FIX_PYC, str(target)], check=True, capture_output=True, text=True)
    before = {p for p in target.rglob("*")}
    text2, formula2, seconds2 = try_reader(python, reader, image, formula_image, work / "trial2")  # as on the target machine
    new = sorted(str(p.relative_to(target)) for p in set(target.rglob("*")) - before)
    if text2 != text or formula2 != formula or new:
        sys.exit(f"The bundled reader is not stable: {text!r} / {text2!r}, formula {formula!r} / {formula2!r}; "
                 f"new files: {new[:10]}")
    print(f"  The reader read {text!r}, formula {formula!r}  (start and reading {seconds:.0f} s, with "
          f"{fixed.stdout.strip()} compiled modules {seconds2:.0f} s)")


def paddle_facts(folder):
    """Facts about the folder "paddle" for the manuals"""
    def version(package):
        return next((d.name[len(package) + 1:-len(".dist-info")]
                     for d in (folder / "Lib" / "site-packages").glob(f"{package}-*.dist-info")), "?")
    python = subprocess.run([str(folder / "python.exe"), "-I", "-B", "-c", "import sys; print(*sys.version_info[:3], sep='.')"], check=True,
                            capture_output=True, text=True).stdout.strip()
    return {"@PYTHON@": python, "@PADDLEOCR@": version("paddleocr"), "@PADDLEPADDLE@": version("paddlepaddle"),
            "@MODELS@": ", ".join(sorted(m.name for m in (folder / "modelle" / "official_models").iterdir())),
            "@RUNTIME@": ", ".join(sorted(d.name for d in folder.glob("*.dll") if RUNTIME.match(d.name.lower())))}


def fixed_zip(target, app, paths):
    """ZIP with a fixed time and order: the same content gives the same file byte for byte, and so the same checksum"""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(paths, key=lambda p: p.relative_to(app).as_posix()):
            i = zipfile.ZipInfo(p.relative_to(app).as_posix() + ("/" if p.is_dir() else ""), (2026, 1, 1, 0, 0, 0))
            i.compress_type, i.external_attr = zipfile.ZIP_DEFLATED, 0x10 if p.is_dir() else 0x20
            if p.is_dir():
                z.writestr(i, b"")
            else:
                with open(p, "rb") as source, z.open(i, "w") as f:
                    shutil.copyfileobj(source, f, 1 << 20)


def contents(folder):
    """All files and empty folders in it"""
    return [p for p in folder.rglob("*") if p.is_file() or not any(p.iterdir())]


def pack_parts(app, zip_target):
    """PaddleOCR and the formulas separately, for modules.py: one ZIP each next to zip_target, and modules.json with address and checksum (in the
    program folder app and, for the next build, here). -> content of modules.json"""
    models = app / "paddle" / "modelle" / "official_models"
    formulas = [p for p in contents(app / "paddle") if p.relative_to(app / "paddle").parts[:2] == ("modelle", "official_models")
                and p.relative_to(models).parts[0] in FORMULA_MODELS]
    paddle = sorted(set(contents(app / "paddle")) - set(formulas))
    known = json.loads((HERE / "modules.json").read_text(encoding="utf-8")) if (HERE / "modules.json").is_file() else {}
    parts = {}
    for name, paths in (("paddleocr", paddle), ("formulas", formulas)):
        target = zip_target.with_name(f"{NAME}_module_{name}.zip")
        fixed_zip(target, app, paths)
        with open(target, "rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        old = known.get(name, {})
        same = old.get("sha256") == sha
        parts[name] = {"url": old["url"] if same else f"{RELEASES}v{VERSION}/{target.name}", "size": target.stat().st_size, "sha256": sha,
                       "space": sum(p.stat().st_size for p in paths if p.is_file())}
        print(f"Part {name}: {target.stat().st_size / 1e6:.0f} MB, {len(paths)} entries, "
              + ("unchanged, keeps its address " if same else "new, upload it to the release: ") + parts[name]["url"])
    (HERE / "modules.json").write_text(json.dumps(parts, indent=1) + "\n", encoding="utf-8", newline="\n")
    shutil.copy2(HERE / "modules.json", app)
    return parts


def download_parts(app, work):
    """The folder "paddle" from the two parts of an earlier release (modules.json) instead of the build machine's environment.
    -> content of modules.json"""
    import modules
    parts = modules.catalog()
    for name, part in parts.items():
        archive = work / f"{name}.zip"
        modules.fetch(part["url"], archive, part["size"], part["sha256"], lambda done: None, lambda: False)       # (stops if the checksum is wrong)
        with zipfile.ZipFile(archive) as z:
            z.extractall(app)
        archive.unlink()
        print(f"Part {name}: downloaded and verified, {part['url']}")
    shutil.copy2(HERE / "modules.json", app)
    return parts


def installer(app, zip_target, parts, longest):
    """PDF-OCR_Setup.exe next to zip_target: the program without the folder "paddle"; parts: the two parts to download (modules.json)"""
    candidates = [os.environ.get("ISCC"), *(Path(os.environ[p]) / "Inno Setup 7" / "ISCC.exe" for p in ("ProgramFiles", "ProgramFiles(x86)") if p in os.environ),
                  shutil.which("ISCC")]                # (last: on GitHub's machines this is Inno Setup 6)
    iscc = next((k for k in candidates if k and Path(k).is_file()), None)
    if not iscc:
        sys.exit("Inno Setup 7 is missing (ISCC.exe, see above): the ZIP is finished, the installer has not been built")
    defines = {"Version": VERSION, "Source": app, "Output": zip_target.parent, "LongestPath": longest, "Image": HERE / "installer.png"}
    for name, k in parts.items():
        n = name.capitalize()
        defines |= {f"{n}Url": k["url"], f"{n}Size": k["space"], f"{n}Sha": k["sha256"], f"{n}MB": round(k["size"] / 1e6)}
    subprocess.run([str(iscc), "/Qp", *(f"/D{k}={v}" for k, v in defines.items()), str(HERE / "installer.iss")], check=True)
    setup = zip_target.with_name(f"{NAME}_Setup.exe")
    print(f"Installer: {setup}  ({setup.stat().st_size / 1e6:.0f} MB)")


def main():
    switches = [a for a in sys.argv[1:] if a.startswith("--")]
    targets = [a for a in sys.argv[1:] if not a.startswith("--")]
    if set(switches) - {"--test-tools-only", "--download-parts"} or len(targets) > 1:
        sys.exit(__doc__)
    download = "--download-parts" in switches
    zip_target = Path(targets[0]) if targets else HERE.parent / f"{NAME}_portable.zip"
    if "--test-tools-only" in switches:
        return pack_test_tools(zip_target)
    zip_target.parent.mkdir(parents=True, exist_ok=True)
    if not download and not (PADDLE_ENV / "pyvenv.cfg").is_file():
        sys.exit(f"The PaddleOCR environment {PADDLE_ENV} is missing: setup_paddle.cmd sets it up, --download-parts does without it.")
    work = Path(tempfile.mkdtemp(prefix="pdf-ocr-build-"))
    print("Building in", work)
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
                    "--name", NAME, "--icon", str(HERE / "pdf-ocr.ico"), "--version-file", str(version_info(work / "version.txt")),
                    "--distpath", str(work / "dist"), "--workpath", str(work / "build"),
                    "--specpath", str(work), "--exclude-module", "ocrmypdf",
                    "--exclude-module", "matplotlib", "--exclude-module", "IPython",
                    str(HERE / "pdf_ocr.py")], check=True)
    app = work / "dist" / NAME
    # Root certificates for modules.py (a fresh Windows does not have all of them yet)
    import certifi
    shutil.copy2(certifi.where(), app / "_internal" / "cacert.pem")

    # Tesseract (only the program and the DLLs it needs)
    tdir = app / "tesseract"
    tdir.mkdir()
    shutil.copy2(TESS_DIR / "tesseract.exe", tdir)
    for dll in dll_closure(TESS_DIR / "tesseract.exe"):
        shutil.copy2(dll, tdir)
    # Remove debug sections and check that Tesseract still recognizes exactly the same
    sample = work / "sample.png"
    import pymupdf
    page = pymupdf.open()
    p = page.new_page(width=300, height=80)
    p.insert_text((10, 45), "Prüfung: Größe 12,50 € – Straße", fontsize=16)
    p.get_pixmap(dpi=300).save(str(sample))
    before = tesseract_output(tdir, sample)
    backup = work / "tess_backup"
    shutil.copytree(tdir, backup)
    saved = sum(strip_debug_sections(f) for f in sorted(tdir.glob("*.dll")) + [tdir / "tesseract.exe"])
    if saved and tesseract_output(tdir, sample) == before and before:
        print(f"Debug sections removed: {saved / 2**20:.0f} MB saved, same recognition")
    else:
        print("Debug sections NOT removed (the result differed), the original files stay")
        shutil.rmtree(tdir)
        shutil.copytree(backup, tdir)
    for doc in ("LICENSE", "AUTHORS", "README.md", "sbom.spdx.json"):
        if (TESS_DIR / "doc" / doc).exists():
            shutil.copy2(TESS_DIR / "doc" / doc, tdir)

    # The video module of OpenCV is not needed
    for f in (app / "_internal" / "cv2").glob("opencv_videoio_ffmpeg*.dll"):
        f.unlink()

    # Language data, configuration, word lists, font, icon
    td = app / "tessdata"
    td.mkdir()
    for f in ("deu.traineddata", "osd.traineddata"):
        shutil.copy2(HERE / "tessdata" / f, td)
    # Fraktur: exactly the model the recognition would take (the first of FRAKTUR_MODELS that is there)
    fraktur = next((m for m in FRAKTUR_MODELS if (HERE / "tessdata" / f"{m}.traineddata").exists()), None)
    if fraktur:
        shutil.copy2(HERE / "tessdata" / f"{fraktur}.traineddata", td)
    print("Fraktur model:", fraktur or "none")
    # Fast mode: integer version of the same model (combine_tessdata -c turns it into int8 weights)
    shutil.copy2(HERE / "tessdata" / "deu.traineddata", td / "deu_int.traineddata")
    subprocess.run([str(TESS_DIR / "combine_tessdata.exe"), "-c", str(td / "deu_int.traineddata")],
                   check=True, capture_output=True)
    for sub in ("configs", "tessconfigs"):
        shutil.copytree(HERE / "tessdata" / sub, td / sub)
    shutil.copytree(HERE / "wordlists", app / "wordlists")
    for f in ("glyphless.ttf", "pdf-ocr.ico"):
        shutil.copy2(HERE / f, app)
    (app / "source").mkdir()
    for f in SOURCES:
        shutil.copy2(HERE / f, app / "source")

    shutil.copy2(HERE / "gpu_requirements.txt", app)
    if download:
        parts = download_parts(app, work)
    else:
        bundle_paddle(app, work, sample)
        parts = pack_parts(app, zip_target)
    files = [p for p in app.rglob("*") if p.is_file()]
    size = sum(p.stat().st_size for p in files)
    longest = max(len(str(p.relative_to(app))) for p in files)
    import modules
    values = paddle_facts(app / "paddle") | {
        "@VERSION@": VERSION, "@PATH@": str(longest),
        "@PADDLEOCR_MB@": f"{(parts['paddleocr']['size'] + sum(size for _, size, _ in modules.ONNX_FILES)) / 1e6:.0f} MB",
        "@FORMULAS_MB@": f"{parts['formulas']['size'] / 1e6:.0f} MB"}
    for name in ("LIESMICH.txt", "README.txt", "LICENSES.txt"):
        text = (HERE / "docs" / name).read_text(encoding="utf-8")
        for placeholder, value in values.items():
            text = text.replace(placeholder, value)
        if rest := re.findall(r"@[A-Z_]+@", text):
            sys.exit(f"{name}: placeholders not replaced: {sorted(set(rest))}")
        (app / name).write_text(text, encoding="utf-8-sig", newline="\r\n")

    # ZIP (including empty folders: paddle\modelle\temp)
    if zip_target.exists():
        zip_target.unlink()
    with zipfile.ZipFile(zip_target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(app.rglob("*")):
            if p.is_file() or not any(p.iterdir()):
                z.write(p, Path(NAME) / p.relative_to(app))
    print(f"Done: {zip_target}  ({zip_target.stat().st_size / 2**20:.0f} MB packed, "
          f"{size / 2**20:.0f} MB unpacked, {len(files) + 3} files, longest path in the folder {longest} characters)")
    installer(app, zip_target, parts, longest)
    if (HERE / "test").is_dir():
        pack_test_tools(zip_target)
    print("Folder:", app)


def pack_test_tools(zip_target):
    """The test tools as a separate ZIP next to zip_target (not part of the program): unpacked as the folder "test" next to
    PDF-OCR.exe."""
    test_zip = zip_target.with_name(zip_target.stem.split("_portable")[0] + "_test.zip")
    tests = sorted(f for f in (HERE / "test").iterdir()
                   if f.suffix in (".py", ".json") or f.name in ("LIESMICH.txt", "messungen.jsonl", "wahrheit_regeln.txt"))
    with zipfile.ZipFile(test_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in tests:
            z.write(f, Path("test") / f.name)
    print(f"Test tools: {test_zip}  ({len(tests)} files)")


if __name__ == "__main__":
    main()
