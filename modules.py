"""Modules of PDF-OCR that can be downloaded and removed one by one:

  paddleocr  accuracy "Best": PaddleOCR with its own Python (folder "paddle")
  formulas   recognize formulas: two models in paddle\\modelle\\official_models (needs "paddleocr")
  vl         handwriting with a graphics card: PaddlePaddle for CUDA, Qwen and llama.cpp (folder "paddle_gpu", needs "paddleocr")
  hw         GLM-OCR and llama.cpp (folder "handschrift", needs "paddleocr"): handwriting and formulas without such a card, only formulas next to Qwen
  kurrent    Kurrent Transcriber and llama.cpp (folder "kurrent", needs "paddleocr"): old German handwriting (Kurrent, Sütterlin), on any computer

paddleocr and formulas are chosen in the installer (installer.iss) or later in the settings (pdf_ocr.py); the portable ZIP contains them.
The program itself always downloads vl, hw and kurrent. Without a window:  PDF-OCR.exe --download paddleocr formulas vl
If a new version of the program brings a better model for hw or the faster runtime for paddleocr, it is offered for download; the old one works until then
(outdated).

Where from: paddleocr and formulas as a ZIP from a GitHub release, with address, size and SHA-256 in modules.json (written by build_portable.py).
vl: the packages in exactly the versions from gpu_requirements.txt (pypi.org, paddlepaddle.org.cn); the models and llama.cpp with a fixed size
and SHA-256 (QWEN_FILES, HW_FILES, KURRENT_FILES). An interrupted download continues where it was.

A module is created under a preliminary name and only gets its real one when it is complete, so the program never sees half a module.
For vl, a copy of the bundled Python gets the packages for the graphics card; it needs no installed Python, and the program folder can be
moved afterwards. Removing works the other way round: first rename (REMOVED), then delete. If a file is still in use, the renaming already
fails and the module stays whole. (The folder names are German because existing installations have them.)"""
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import readers
from language import T, decimal, percentage

HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
DOWNLOADS = HERE / "laden"                                  # downloads that have been started; the folder is deleted when it is empty
GPU, GPU_NEW = HERE / "paddle_gpu", HERE / "paddle_gpu.neu"
REMOVED = HERE / "entfernt"                            # modules moved here until they are deleted
HANDWRITING, HANDWRITING_NEW = HERE / "handschrift", HERE / "handschrift.neu"
KURRENT, KURRENT_NEW = HERE / "kurrent", HERE / "kurrent.neu"
ONNX, ONNX_NEW = HERE / "paddle" / "onnx", HERE / "paddle" / "onnx.neu"       # belongs to paddleocr
NAMES = {"paddleocr": "PaddleOCR", "formulas": "Recognize formulas", "vl": "Handwriting (graphics card)", "hw": "Recognize handwriting",      # vl: Qwen, hw: GLM-OCR
         "kurrent": "Old German handwriting"}
OLD_NAMES = {"folien": "paddleocr", "formeln": "formulas", "hs": "hw"}              # up to version 2.6; still valid without a window
NEEDS = {"paddleocr": (), "formulas": ("paddleocr",), "vl": ("paddleocr",), "hw": ("paddleocr",), "kurrent": ("paddleocr",)}

LLAMA = "https://github.com/ggml-org/llama.cpp/releases/download/b13655/"                # MIT licence; plus CUDA libraries from NVIDIA
QWEN = "https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/3885219b6810b007914f3a7950a8d1b469d598a5/"    # Apache-2.0
QWEN_FILES = [  # (address, size, SHA-256)
    (LLAMA + "llama-b13655-bin-win-cuda-12.4-x64.zip", 409746945, "4a5620a87580c2fda3828a5e090689b83903b1746599db5d51f5b8053f7c876e"),
    (LLAMA + "cudart-llama-bin-win-cuda-12.4-x64.zip", 391443627, "8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6"),
    (QWEN + "mmproj-F16.gguf", 918166080, "f70dc3509053962b0d0d3ee8a7eacebf5d60aa560cad78254ae8698516ae029f"),
    (QWEN + "Qwen3.5-9B-UD-Q4_K_XL.gguf", 5966095584, "6f5d30666c2d8ae16a306e616d95341dcf3cc46810df84d7e6f5a7d1e4c1b293"),
]
GLM = "https://github.com/Syntroxx/PDF-OCR/releases/download/v2.10.0/"      # GLM-OCR (MIT), trained further on German handwriting (docs/LICENSES.txt)
LAYOUT = "https://huggingface.co/PaddlePaddle/PP-DocLayout_plus-L/resolve/aa52b8528c84f9b1a34ac3a88fe0e576edb9d11d/"      # Apache-2.0
HW_FILES = [
    (LLAMA + "llama-b13655-bin-win-vulkan-x64.zip", 31158741, "61fe6f444d2e2e818a89f4b61a2f549ea5ecda89ad79062b342c6be85e4590e9"),      # for processor and Vulkan
    (LAYOUT + "config.json", 6074, "adc92346e7ecc5d54dc9ed224c754c9237f56e5d88b0c9208db08cb315d66c09"),
    (LAYOUT + "inference.yml", 1838, "d60f782a16f96afb27e8280399899a94c3e9ffc694ffb2f913ea00af1c522f1e"),
    (LAYOUT + "inference.json", 1081621, "99bd09c0a1b9e88d35c65c305b91711d98055fc94b4a6eecd50da02e04729384"),
    (LAYOUT + "inference.pdiparams", 129307978, "24ca3e2e442164505e250deef59f7ee9a54ea12dd32875c9cd6155d959dc97da"),
    (GLM + "mmproj-GLM-OCR-German-handwriting-Q8_0.gguf", 484403648, "7174715fae617d22214b8d55ea8693a6f831aa179624a7cc2e23dc5adedd3a5e"),
    (GLM + "GLM-OCR-German-handwriting-Q8_0.gguf", 950433408, "86b78beabc8f5bcafbab19905029bc04afb0f4aec3d3ec87ee1bcbad90b11d2b"),
]
TRANSCRIBER = "https://huggingface.co/13fragments/kurrent-transcriber-1b-GGUF/resolve/5c4c1d14df017c3f2d3de792c01db807d0a1a91f/"      # CC BY-SA 4.0
KURRENT_FILES = [
    HW_FILES[0],
    (TRANSCRIBER + "NOTICE", 10061, "50e3c42fb1a429ca1646c555da58dad9c229fcef9b0d8183f7d6524be1260bb3"),        # who made it, and from what
    (TRANSCRIBER + "mmproj-q8_0.gguf", 449453632, "0dc5c0685d72dfd7b3d56425ff6ed9f3e5dd7a90984e230e4189e04fb11d9f86"),
    (TRANSCRIBER + "text-q8_0.gguf", 639445056, "14c00ac4a776014e2c5bd5422765087405bfde242d4e4c81e7f43a700f497a6a"),
]
# PaddleOCR in the format of ONNX Runtime: with DirectML it calculates on any graphics unit (readers.onnx). Part of the module paddleocr since version 2.12
PADDLE_ONNX = "https://huggingface.co/PaddlePaddle/{}_onnx/resolve/{}/inference."      # Apache-2.0
ONNX_FILES = [
    ("https://files.pythonhosted.org/packages/88/ea/33814eb0ec96775eda4c1d30b0d86e91d7d2cd0d84c66d3915aef0e06fa3/onnxruntime_directml-1.24.4-cp312-cp312-win_amd64.whl",
     25111930, "f2ecb68b7b7b259d2ef3112ae760149f9b5a1e7c0fbb73d539da6250a648a614"),                                                                      # MIT
    (PADDLE_ONNX.format("PP-OCRv6_medium_det", "61323801669c338b7891481ec7bac61ce31b576a") + "yml", 886, "7298d5ead546584af2504d03355f881ac7a7bc0eb1e282d3e159277c1d0af871"),
    (PADDLE_ONNX.format("PP-OCRv6_medium_det", "61323801669c338b7891481ec7bac61ce31b576a") + "onnx", 62032837, "eb13b44b25bb36f89528b68720af8a61d9cf381176107f465db1757b65d086e1"),
    (PADDLE_ONNX.format("PP-OCRv6_medium_rec", "50c7eacafc52fa7bcf4194e8cd08e46f8558504b") + "yml", 150580, "991b700facf5b50a7de193468207d5f4255b538dde0d312ae3b7c7a9b6873129"),
    (PADDLE_ONNX.format("PP-OCRv6_medium_rec", "50c7eacafc52fa7bcf4194e8cd08e46f8558504b") + "onnx", 76554979, "9c09abf0957f7968c7586464b7397b84ad2387a0497a351af40e9acc71b673ba"),
    (PADDLE_ONNX.format("PP-DocLayout_plus-L", "feb74619326f634e0e883218598096a3733ad9f7") + "yml", 1838, "d60f782a16f96afb27e8280399899a94c3e9ffc694ffb2f913ea00af1c522f1e"),
    (PADDLE_ONNX.format("PP-DocLayout_plus-L", "feb74619326f634e0e883218598096a3733ad9f7") + "onnx", 129736329, "77afb2caa74dd13240d087d2eced91d7fcd2caebd16006a0a66162fc8707ff0e"),
]
# Only what llama-server needs, not the other programs in the ZIP
QWEN_NEEDS = ("llama-server.exe", "llama-server-impl.dll", "llama-common.dll", "llama.dll", "mtmd.dll", "libomp.dll", "ggml", "cublas",
                "cudart", "LICENSE")
PACKAGES = 2.32e9                 # bytes: the packages from gpu_requirements.txt (measured; only for the display)
GPU_SPACE = 15.5e9              # vl needs this much space while it is set up (12.7 GB afterwards)
RESERVE = 0.5e9
ATTEMPTS = 6                    # a download may break off this many times in a row without any progress
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Failure(Exception):
    """Something could not be downloaded; the text is for the user"""


class Cancelled(Exception):
    pass


def amount(b, unit=None):
    """415e6 -> "415 MB", 10.1e9 -> "10 GB", 1.24e9 -> "1.2 GB"; with unit in exactly this one, without naming it"""
    if unit is None:
        unit = "GB" if b >= 0.9995e9 else "MB"
        return f"{amount(b, unit)} {unit}"
    if unit == "MB":
        return f"{b / 1e6:.0f}"
    return decimal(b / 1e9, 0 if b >= 9.95e9 else 1)


def of_total(done, total):
    """"120 of 415 MB" """
    unit = "GB" if total >= 0.9995e9 else "MB"
    return T("{done} of {total} {unit}", done=amount(done, unit), total=amount(total, unit), unit=unit)


# ---------------------------------------------------------------------------------------- What is there, what is missing
def catalog():
    """modules.json -> {"paddleocr": {"url", "size", "sha256", "space"}, "formulas": …}; empty without the file"""
    try:
        d = json.loads(Path(os.environ.get("PDF_OCR_MODULES") or HERE / "modules.json").read_text(encoding="utf-8"))
        return {k: d[k] for k in ("paddleocr", "formulas") if {"url", "size", "sha256", "space"} <= set(d.get(k) or ())}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def graphics_card():
    """(name, memory in GB) of the first NVIDIA graphics card, or None"""
    for exe in (Path(os.environ.get("SystemRoot") or "C:/Windows") / "System32" / "nvidia-smi.exe", shutil.which("nvidia-smi")):
        if exe and Path(exe).is_file():
            try:
                r = subprocess.run([str(exe), "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"], capture_output=True, text=True,
                                   timeout=20, creationflags=NO_WINDOW)
                name, mib = r.stdout.strip().splitlines()[0].rsplit(",", 1)
                return name.strip().removeprefix("NVIDIA ").removeprefix("GeForce "), float(mib) / 1024
            except (OSError, ValueError, IndexError, subprocess.SubprocessError):
                pass
    return None


def bundled():
    """The Python that comes with PaddleOCR (not the venv of a development folder)"""
    return (HERE / "paddle" / "python.exe").is_file()


def downloadable(name):
    """Can the module be downloaded here? (Whether it is missing is known to readers.py, whether there is a graphics card to graphics_card())"""
    if name in ("vl", "hw", "kurrent"):
        return (name != "vl" or (HERE / "gpu_requirements.txt").is_file()) and (bundled() or "paddleocr" in catalog())
    return name in catalog()


def _file_name(url):
    return url.rsplit("/", 1)[1]


def download_size(name):
    """So many bytes the module downloads"""
    if name == "vl":
        return int(PACKAGES + sum(g for _, g, _ in QWEN_FILES))
    if name in ("hw", "kurrent"):
        return sum(g for _, g, _ in _local(name)[0])
    return catalog().get(name, {}).get("size", 0) + (sum(g for _, g, _ in ONNX_FILES) if name == "paddleocr" else 0)


def _place(folder, url):
    """Where a downloaded file is in the folder of a model"""
    part = "layout" if url.startswith(LAYOUT) else url.split("/")[4].removesuffix("_onnx") if "_onnx/resolve/" in url else ""
    return folder / part / _file_name(url)


def _local(name):
    """(files, folder, folder during setup) of a module that consists of single files: hw, kurrent, and what paddleocr has besides its ZIP"""
    return {"hw": (HW_FILES, HANDWRITING, HANDWRITING_NEW), "kurrent": (KURRENT_FILES, KURRENT, KURRENT_NEW), "paddleocr": (ONNX_FILES, ONNX, ONNX_NEW)}[name]


def _installed(folder, url, size):
    """Does the installed module have this file, or, for an archive, what was unpacked from it?"""
    p = _place(folder, url)
    if p.suffix == ".whl":
        return (folder / ("-".join(p.name.split("-")[:2]) + ".dist-info")).is_dir()
    return p.with_name("llama-server.exe").is_file() if p.suffix == ".zip" else p.is_file() and p.stat().st_size == size


def _new_files(name):
    """What a download of hw or kurrent consists of: everything, or only what has changed since it was installed"""
    files, folder, _ = _local(name)
    return [f for f in files if not _installed(folder, *f[:2])]


def newest(name):
    """Name of the model that hw gets now, or of the runtime that paddleocr gets"""
    return _file_name((HW_FILES[-1] if name == "hw" else ONNX_FILES[0])[0])


def outdated(name):
    """Is there something newer for the installed module? The program also works with the old one."""
    return (bundled() if name == "paddleocr" else name in ("hw", "kurrent") and _local(name)[1].is_dir()) and bool(_new_files(name))


def missing_bytes(name):
    """So many bytes of it are still missing: because it was interrupted, or because there is a newer model"""
    try:
        if name == "vl":
            q = (GPU if GPU.is_dir() else GPU_NEW) / "qwen.neu"
            return download_size(name) - sum(p.stat().st_size for p in q.glob("*") if p.suffix in (".teil", ".gguf"))
        if name in ("hw", "kurrent") or name == "paddleocr" and bundled():
            files = [(_place(_local(name)[2], url), size) for url, size, _ in _new_files(name)]
            return sum(size - sum(q.stat().st_size for q in (p, p.with_name(p.name + ".teil")) if q.is_file()) for p, size in files)
        return download_size(name) - (DOWNLOADS / f"{name}.zip.teil").stat().st_size
    except OSError:
        return download_size(name)


# ---------------------------------------------------------------------------------------- Download
def _tls_context():
    """Certificates from Windows and the bundled list from Mozilla: a fresh Windows only fetches some root certificates when one of its own
    programs needs them"""
    k = ssl.create_default_context()
    bundles = [Path(getattr(sys, "_MEIPASS", HERE)) / "cacert.pem", HERE / "paddle/Lib/site-packages/certifi/cacert.pem"]
    for p in bundles:
        if p.is_file():
            k.load_verify_locations(str(p))
            break
    return k


def _reason(e):
    """Download errors in words"""
    if isinstance(e, urllib.error.HTTPError):
        return T("The server returned error {code}.", code=e.code)
    if isinstance(e, OSError) and e.errno == 28:
        return T("The disk is full.")
    if isinstance(e, (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, ssl.SSLError)):
        return T("The internet connection was interrupted.")
    return str(e)


def _pause(seconds, cancelled):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cancelled():
            raise Cancelled
        time.sleep(0.1)


def _checksum(p, cancelled):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while b := f.read(1 << 22):
            if cancelled():
                raise Cancelled
            h.update(b)
    return h.hexdigest()


def fetch(url, target, download_size, sha, notify, cancelled):
    """Download a file, notify(bytes) as it goes. Until it is verified it is called "….teil"; an existing rest is continued."""
    part = target.with_name(target.name + ".teil")
    if target.is_file() and target.stat().st_size == download_size:
        notify(download_size)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    in_vain, wrong, tls = 0, 0, _tls_context()
    while True:
        done = begin = part.stat().st_size if part.is_file() else 0
        reason = T("The internet connection was interrupted.")
        if done < download_size:
            try:
                r = urllib.request.Request(url, headers={"User-Agent": "PDF-OCR", **({"Range": f"bytes={done}-"} if done else {})})
                with urllib.request.urlopen(r, timeout=30, context=tls) as source, open(part, "ab" if done and source.status == 206 else "wb") as f:
                    done = f.tell()
                    while done < download_size and (b := source.read(1 << 18)):
                        if cancelled():
                            raise Cancelled
                        f.write(b)
                        done += len(b)
                        notify(done)
            except urllib.error.HTTPError as e:
                if e.code in (403, 404, 410):
                    raise Failure(T("{name} is no longer on the server (error {code}).", name=target.name, code=e.code)) from e
                reason = _reason(e)
            except (OSError, http.client.HTTPException) as e:
                reason = _reason(e)
                if isinstance(e, OSError) and e.errno == 28:
                    raise Failure(T("This drive (FAT32) cannot store files larger than 4 GB: please move the program folder to another one.")
                                 if done > 4.29e9 else reason) from e
        if done >= download_size:
            if done == download_size and _checksum(part, cancelled) == sha:
                part.replace(target)
                return
            part.unlink()                               # damaged: start again from the beginning
            wrong += 1
            if wrong == 2:
                raise Failure(T("{name} arrives damaged (wrong checksum).", name=target.name))
            continue
        in_vain = 0 if done > begin else in_vain + 1
        if in_vain == ATTEMPTS:
            raise Failure(reason)
        _pause(min(2 ** in_vain, 15), cancelled)


def _check_space(needed):
    free = shutil.disk_usage(HERE).free
    if free < needed + RESERVE:
        raise Failure(T("Not enough disk space: {needed} needed, {free} free.", needed=amount(needed + RESERVE), free=amount(free)))


def _persistently(action, attempts=40):
    """Renaming fails on Windows as long as the virus scanner still has a fresh file open"""
    for attempt in range(attempts):
        try:
            return action()
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.5)


def _remove(folders):
    shutil.rmtree(folders, ignore_errors=True)


def _move_in(source, target):
    """Move source to where target is (same drive); if the folder already exists, move the contents into it"""
    if source.is_dir() and target.is_dir():
        for p in list(source.iterdir()):
            _move_in(p, target / p.name)
        source.rmdir()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        _persistently(lambda: os.replace(source, target))


def _exchange(new, target):
    """Put the folder new in the place of target. What was there goes to REMOVED; if something is in use, it stays or comes back."""
    REMOVED.mkdir(exist_ok=True)
    old = REMOVED / f"{target.name}-{time.time_ns()}"
    _persistently(lambda: os.replace(target, old), attempts=6)
    try:
        _persistently(lambda: os.replace(new, target))
    except OSError:
        _persistently(lambda: os.replace(old, target))
        raise


def _download_zip(name, notify, cancelled):
    """paddleocr, formulas: download the ZIP, unpack it next to the program, move it in"""
    k = catalog()[name]
    archive, new = DOWNLOADS / f"{name}.zip", DOWNLOADS / f"{name}.neu"
    total = k["size"]
    _check_space(missing_bytes(name) + k["space"])
    fetch(k["url"], archive, total, k["sha256"], lambda done: notify(T("downloading: {progress}", progress=of_total(done, total)), done / total * 0.8), cancelled)
    _remove(new)
    with zipfile.ZipFile(archive) as z:
        entries = z.infolist()
        if (longest := len(str(HERE)) + 1 + max(len(i.filename) for i in entries)) > 259:
            raise Failure(T("The path of the program folder is too long (Windows allows 259 characters, {n} would be needed): please choose a shorter one.", n=longest))
        total_size, done, last_percent = sum(i.file_size for i in entries) or 1, 0, -1
        for i in entries:
            if cancelled():
                raise Cancelled
            z.extract(i, new)
            done += i.file_size
            if (p := done * 100 // total_size) != last_percent:
                last_percent = p
                notify(T("unpacking: {percent}", percent=percentage(p / 100)), 0.8 + 0.2 * done / total_size)
    for p in list(new.iterdir()):
        _move_in(p, HERE / p.name)
    _remove(new)
    archive.unlink()


# ---------------------------------------------------------------------------------------- Handwriting with a graphics card
START_TRIAL = ("import sys, paddle, paddleocr; "
              "sys.exit(not paddle.device.is_compiled_with_cuda() or paddle.device.cuda.device_count() < 1)")


def _run(command, cancelled, on_line=None, **environment):
    """Run a program without a window, every line of output to on_line(). -> (return code, last lines)"""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "PIP_"))}
    p = subprocess.Popen([str(b) for b in command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", env={**env, **environment}, cwd=HERE, creationflags=NO_WINDOW)
    finished = threading.Event()

    def watch():                                        # while pip quietly sets things up, there is no line for minutes
        while not finished.wait(0.2):
            if cancelled():
                p.kill()
                return
    threading.Thread(target=watch, daemon=True).start()
    last_lines = []
    try:
        for z in p.stdout:
            if z.strip() and not z.startswith("Progress "):
                last_lines = last_lines[-11:] + [z.strip()]
            if on_line:
                on_line(z)
        p.wait()
    finally:
        finished.set()
        if p.poll() is None:
            p.kill()
    if cancelled():
        raise Cancelled
    return p.returncode, last_lines


def _python_of(environment):
    return next((c for c in (environment / "Scripts" / "python.exe", environment / "python.exe") if c.is_file()), None)


def _create_python(target, cancelled):
    """The bundled Python to target, without its packages but with pip. python312._pth keeps it away from everything else on the computer; the
    folder can be moved. In the development folder "paddle" is a venv, and another one is created."""
    source = HERE / "paddle"
    if not bundled():
        venv = source / "Scripts" / "python.exe"
        if not venv.is_file() or _run([venv, "-m", "venv", target], cancelled)[0]:
            raise Failure(T("PaddleOCR is needed first (accuracy “Best”)."))
        return
    target.mkdir(exist_ok=True)
    for f in source.iterdir():
        if f.is_file() and f.name != "python.exe":
            shutil.copy2(f, target)
    shutil.copytree(source / "DLLs", target / "DLLs", dirs_exist_ok=True)
    shutil.copytree(source / "Lib", target / "Lib", dirs_exist_ok=True,
                    ignore=lambda folders, _: ["site-packages"] if Path(folders) == source / "Lib" else [])
    for p in (source / "Lib" / "site-packages").iterdir():
        if p.name == "pip" or p.name.startswith("pip-"):
            shutil.copytree(p, target / "Lib" / "site-packages" / p.name, dirs_exist_ok=True)
    shutil.copy2(source / "python.exe", target)           # last: if it is there, the copy is complete


def _install_packages(python, notify, cancelled):
    """Exactly the tested packages; pip leaves what is already there. notify(bytes) while downloading, notify(None) while setting up"""
    finished, current = 0.0, 0.0
    unit = {"kB": 1e3, "MB": 1e6, "GB": 1e9, "bytes": 1}

    def on_line(z):
        nonlocal finished, current
        if m := re.match(r"Progress (\d+) of (\d+)", z):
            current = int(m[1])
        elif m := re.search(r"(Downloading|Using cached) .*\(([\d.]+) (kB|MB|GB|bytes)\)", z):
            finished += current                           # the file before has been downloaded
            current = 0.0
            if m[1] == "Using cached":
                finished += float(m[2]) * unit[m[3]]
        elif "Installing collected packages" in z:
            return notify(None)
        notify(min(finished + current, PACKAGES))
    code, last_lines = _run([python, "-I", "-X", "utf8", "-m", "pip", "install", "--no-input", "--disable-pip-version-check", "--progress-bar", "raw",
                            "--cache-dir", DOWNLOADS / "pip", "-r", HERE / "gpu_requirements.txt"], cancelled, on_line)
    if code:
        reason = next((z for z in reversed(last_lines) if z.startswith("ERROR")), last_lines[-1] if last_lines else f"exit code {code}")
        raise Failure(T("The packages for the graphics card could not be downloaded: {reason}", reason=reason[:300]))


def _model_present(folders, files):
    return (folders / "llama-server.exe").is_file() and all((folders / _file_name(u)).is_file() for u, *_ in files if u.endswith(".gguf"))


def _download_model(files, new, notify, cancelled):
    """llama.cpp (from its ZIPs only what the server needs) and the files of a model into the folder new, the layout model to new\\layout"""
    new.mkdir(parents=True, exist_ok=True)
    done = 0
    for url, download_size, sha in files:
        name = _file_name(url)
        marker = new / (name + ".entpackt")
        if not marker.exists():
            fetch(url, _place(new, url), download_size, sha, lambda b, done=done: notify(done + b), cancelled)
            if name.endswith(".whl"):                            # a Python package: its folder lies on the search path of the reader services
                with zipfile.ZipFile(new / name) as z:
                    z.extractall(new)
                (new / name).unlink()
                marker.touch()
            if name.endswith(".zip"):
                with zipfile.ZipFile(new / name) as z:
                    for i in z.infolist():
                        if not i.is_dir() and Path(i.filename).name.startswith(QWEN_NEEDS):
                            target = new / ("vulkan" if "vulkan" in i.filename else "") / Path(i.filename).name        # (own folder: hw_reader.VULKAN)
                            target.parent.mkdir(exist_ok=True)
                            with z.open(i) as source, open(target, "wb") as f:
                                shutil.copyfileobj(source, f, 1 << 20)
                (new / name).unlink()
                marker.touch()
        done += download_size
        notify(done)


def _download_local(name, notify, cancelled):
    """hw and kurrent: llama.cpp and the model (hw also needs a layout model); paddleocr: ONNX Runtime and the models for it. Then a trial, it also decides
    whether the graphics unit reads (geraet.json).
    If there is a newer model for an installed module, only that is downloaded; the old one reads until the new one has passed the trial."""
    every, folder, new_folder = _local(name)
    files = _new_files(name)
    if not files:
        return
    needed = {_file_name(url) for url, *_ in every}
    for p in new_folder.glob("*.gguf*"):                    # begun with an older version of the program: there must not be two models
        if p.name.removesuffix(".teil") not in needed:
            p.unlink()
    total = sum(g for _, g, _ in files)
    _check_space(missing_bytes(name) + 0.5e9)
    _download_model(files, new_folder, lambda done: notify(T("downloading: {progress}", progress=of_total(done, total)), done / total * 0.95), cancelled)
    notify(T("Testing: processor or graphics unit …"), 0.96)
    for p in new_folder.glob("*.entpackt"):
        p.unlink()
    for p in list(folder.rglob("*")):                      # what has not changed
        new = new_folder / p.relative_to(folder)
        if p.is_file() and not new.exists() and (p.suffix != ".gguf" or p.name in needed):
            new.parent.mkdir(exist_ok=True)
            shutil.copy2(p, new)
    reason = _trial(name, new_folder, cancelled)
    if reason is not None:
        raise Failure(T("The test failed. Usually there is not enough memory (4 GB must be free): close other programs and try again.")
                     + (f" ({reason[:200]})" if reason else ""))
    while folder.is_dir():
        try:
            _exchange(new_folder, folder)
            break
        except PermissionError:                                 # the old one is reading
            notify(T("waiting until recognition has finished …"), 0.98)
            _pause(1, cancelled)
    else:
        _move_in(new_folder, folder)
    clean_up()


def _trial(name, folder, cancelled):
    """Read a sample with the new module -> None, or why it did not work"""
    if name in ("kurrent", "paddleocr"):
        try:
            (readers.OldScriptService if name == "kurrent" else readers.PaddleService).trial(folder, cancelled)
        except (OSError, RuntimeError, StopIteration) as e:
            return str(e)
        if cancelled():
            raise Cancelled
        return None
    reader = next(p for p in (HERE / "source" / "hw_reader.py", HERE / "hw_reader.py") if p.is_file())
    code, last_lines = _run([readers.paddle_python(), "-I", "-X", "utf8", reader, folder, readers.hw_threads(), "--probe"], cancelled,
                           PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True")
    return None if not code else last_lines[-1] if last_lines else ""


def _download_gpu(notify, cancelled):
    """vl: copy Python, packages, Qwen, trial. If it was set up before version 1.2.0, only Qwen is missing."""
    if not (card := graphics_card()):
        raise Failure(T("No NVIDIA graphics card found. If there is one, its driver is missing (nvidia.com)."))
    folders = GPU if _python_of(GPU) else GPU_NEW
    total = download_size("vl")
    _check_space(GPU_SPACE if folders == GPU_NEW else missing_bytes("vl") - PACKAGES + 1e9)

    def show(done):
        notify(T("downloading: {progress}", progress=of_total(done, total)), done / total * 0.95)
    if not _python_of(folders):
        notify(T("preparing …"), 0.0)
        _create_python(folders, cancelled)
    python = _python_of(folders)
    if _run([python, "-I", "-c", "pass"], cancelled)[0]:
        raise Failure(T("The folder “{name}” belongs to another computer or is damaged: please delete it and try again.",
                       name=folders.name))
    if _run([python, "-I", "-X", "utf8", "-c", START_TRIAL], cancelled)[0]:
        _install_packages(python, lambda done: notify(T("installing packages (a few minutes) …"), PACKAGES / total * 0.95) if done is None else show(done), cancelled)
        code, last_lines = _run([python, "-I", "-X", "utf8", "-c", START_TRIAL], cancelled)
        if code:
            raise Failure(T("The graphics card cannot be used. Usually its driver is too old: install the current one from nvidia.com.")
                         + (f" ({last_lines[-1][:200]})" if last_lines else ""))
        _remove(DOWNLOADS / "pip")
    if not _model_present(folders / "qwen", QWEN_FILES):
        _download_model(QWEN_FILES, folders / "qwen.neu", lambda done: show(PACKAGES + done), cancelled)
        _move_in(folders / "qwen.neu", folders / "qwen")
    notify(T("testing on the graphics card …"), 0.96)
    q = folders / "qwen"
    reader = next(p for p in (HERE / "source" / "vl_reader.py", HERE / "vl_reader.py") if p.is_file())
    code, last_lines = _run([python, "-I", "-X", "utf8", reader, "--probe", "--qwen", q / "llama-server.exe",
                            *(q / _file_name(u) for u, *_ in reversed(QWEN_FILES) if u.endswith(".gguf"))], cancelled,
                           PADDLE_PDX_CACHE_HOME=str(folders / "modelle"))
    if code:
        raise Failure(T("The test on the graphics card failed. If another program is using its memory, please close it and try again (9 GB are needed, "
                        "the {card} has {gb}).", card=card[0], gb=round(card[1])) + (f" ({last_lines[-1][:200]})" if last_lines else ""))
    if folders == GPU_NEW:
        _move_in(GPU_NEW, GPU)


def download(name, notify, cancelled=lambda: False):
    """Download a module and put it in place (takes time; call it in its own thread). notify(text, share 0…1). Raises Failure, Cancelled"""
    try:
        if name == "vl":
            _download_gpu(notify, cancelled)
        elif name in ("hw", "kurrent") or name == "paddleocr" and bundled():
            _download_local(name, notify, cancelled)
        elif name == "paddleocr":
            part = catalog()[name]["size"] / download_size(name)
            _download_zip(name, lambda text, share: notify(text, part * share), cancelled)
            try:
                _download_local(name, lambda text, share: notify(text, part + (1 - part) * share), cancelled)
            except (Failure, OSError, zipfile.BadZipFile):
                pass                                            # it reads, only slower; the settings offer the rest (outdated)
        else:
            _download_zip(name, notify, cancelled)
    except (OSError, zipfile.BadZipFile) as e:
        raise Failure(T("The program folder is write-protected.") if isinstance(e, PermissionError) else _reason(e)) from e
    finally:
        try:
            DOWNLOADS.rmdir()                               # only if it is empty
        except OSError:
            pass


# ---------------------------------------------------------------------------------------- Remove
def folders(name):
    """Folders of a downloaded module. Empty if it is missing or does not belong to this program folder (environment variables, the venv "paddle"
    of a development folder): then there is nothing to remove here."""
    models = HERE / "paddle" / "modelle" / "official_models"
    return [p for p in {"paddleocr": [HERE / "paddle"] if bundled() else [], "vl": [GPU], "hw": [HANDWRITING], "kurrent": [KURRENT],
                        "formulas": [models / m for m in readers.FORMULA_MODELS] if bundled() else []}[name] if p.is_dir()]


def dependents(name):
    """Downloaded modules that do not work without name"""
    return [n for n in NAMES if name in NEEDS[n] and folders(n)]


def used_bytes(name):
    """So many bytes are freed by removing the downloaded module. Counts every file, which takes a while with tens of thousands. Large files that
    are also somewhere else through a hard link (Qwen in the development folder) do not count: their space stays in use."""
    without = {str(p) for p in folders("formulas")} if name == "paddleocr" else ()        # the formula models are in the folder of PaddleOCR
    total_size, stack = 0, [str(p) for p in folders(name)]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for e in entries:
                    if e.is_dir(follow_symlinks=False):
                        stack += [e.path] if e.path not in without else []
                    else:
                        size = e.stat(follow_symlinks=False).st_size
                        if size < 1e8 or os.stat(e.path).st_nlink == 1:
                            total_size += size
        except OSError:
            pass
    return total_size


def remove(name):
    """Make a module and what needs it disappear for the program (immediately) -> number of moved folders. The space is only freed by
    clean_up(). Raises Failure if some of it is still in use; then everything stays as it was."""
    REMOVED.mkdir(exist_ok=True)
    finished = []
    try:
        for source in [p for n in (*dependents(name), name) for p in folders(n)]:
            target = REMOVED / f"{source.name}-{time.time_ns()}"
            _persistently(lambda source=source, target=target: os.replace(source, target), attempts=6)
            finished.append((source, target))
    except OSError as e:
        for source, target in reversed(finished):
            _persistently(lambda source=source, target=target: os.replace(target, source))
        raise Failure(T("It is in use. Please wait until recognition has finished and try again.") if isinstance(e, PermissionError) else _reason(e)) from e
    return len(finished)


def clean_up():
    """Delete what remove() has put aside, even after the program ended in the middle of it; takes a while for large modules"""
    if REMOVED.is_dir():
        _remove(REMOVED)


def main(names):
    """Download modules without a window. -> return code (0: everything is there)"""
    if sys.stdout is None:                                  # PDF-OCR.exe has no console
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    else:
        sys.stdout.reconfigure(encoding="utf-8")
    names = [OLD_NAMES.get(n, n) for n in names]
    if not names or set(names) - set(NAMES):
        print(", ".join(NAMES))
        return 2
    length = 0

    def notify(text, share):
        nonlocal length
        print("\r  " + text.ljust(length), end="", flush=True)
        length = len(text)
    for name in names:
        print(T(NAMES[name]))
        try:
            download(name, notify)
        except Failure as e:
            print(f"\n\n  {e}\n  " + T("Start again to continue where it stopped."))
            return 1
        print("\r  " + T("Done").ljust(length))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
