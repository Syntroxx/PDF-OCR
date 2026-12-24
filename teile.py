"""Module von PDF-OCR, die sich einzeln dazuladen und wieder entfernen lassen:

  folien   Genauigkeit "Maximal": PaddleOCR mit eigenem Python (Ordner "paddle")
  formeln  Formeln erkennen: zwei Modelle in paddle\\modelle\\official_models (braucht "folien")
  vl       Handschrift mit Grafikkarte: PaddlePaddle für CUDA, Qwen und llama.cpp (Ordner "paddle_gpu", braucht "folien")

folien und formeln wählt man im Installer (installer.iss) oder später in den Einstellungen (pdf_ocr.py); in der portablen ZIP liegen sie bei.
vl lädt immer das Programm selbst. Ohne Fenster:  PDF-OCR.exe --laden folien formeln vl

Woher: folien und formeln als ZIP aus einem GitHub-Release, Adresse, Größe und SHA-256 in teile.json (schreibt build_portable.py). vl:
die Pakete in genau den Versionen aus grafikkarte_versionen.txt (pypi.org, paddlepaddle.org.cn), Qwen und llama.cpp mit fester Größe
und SHA-256 (QWEN_DATEIEN). Ein unterbrochener Download geht weiter, wo er war.

Ein Teil entsteht unter einem vorläufigen Namen und bekommt seinen richtigen erst, wenn er vollständig ist – das Programm sieht nie einen
halben Teil. Für vl bekommt eine Kopie des beigelegten Pythons die Pakete für die Grafikkarte; ein installiertes Python braucht es nicht,
und der Programmordner lässt sich danach verschieben. Entfernt wird umgekehrt: erst umbenennen (ENTFERNT), dann löschen. Ist noch eine Datei
in Benutzung, scheitert schon das Umbenennen, und das Modul bleibt ganz."""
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

import folienmodus
from sprache import T, komma, prozent

HERE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
LADEN = HERE / "laden"                                  # angefangene Downloads; leer wird der Ordner gelöscht
GPU, GPU_NEU = HERE / "paddle_gpu", HERE / "paddle_gpu.neu"
ENTFERNT = HERE / "entfernt"                            # hierher verschobene Module, bis sie gelöscht sind
HANDSCHRIFT, HANDSCHRIFT_NEU = HERE / "handschrift", HERE / "handschrift.neu"
NAMEN = {"folien": "PaddleOCR", "formeln": "Formeln erkennen", "vl": "Handschrift mit Grafikkarte", "hs": "Handschrift erkennen"}      # vl: Qwen, hs: GLM-OCR
BRAUCHT = {"folien": (), "formeln": ("folien",), "vl": ("folien",), "hs": ("folien",)}

LLAMA = "https://github.com/ggml-org/llama.cpp/releases/download/b13655/"                # MIT-Lizenz; dazu CUDA-Bibliotheken von NVIDIA
QWEN = "https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/3885219b6810b007914f3a7950a8d1b469d598a5/"    # Apache-2.0
QWEN_DATEIEN = [  # (Adresse, Größe, SHA-256)
    (LLAMA + "llama-b13655-bin-win-cuda-12.4-x64.zip", 409746945, "4a5620a87580c2fda3828a5e090689b83903b1746599db5d51f5b8053f7c876e"),
    (LLAMA + "cudart-llama-bin-win-cuda-12.4-x64.zip", 391443627, "8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6"),
    (QWEN + "mmproj-F16.gguf", 918166080, "f70dc3509053962b0d0d3ee8a7eacebf5d60aa560cad78254ae8698516ae029f"),
    (QWEN + "Qwen3.5-9B-UD-Q4_K_XL.gguf", 5966095584, "6f5d30666c2d8ae16a306e616d95341dcf3cc46810df84d7e6f5a7d1e4c1b293"),
]
GLM = "https://huggingface.co/ggml-org/GLM-OCR-GGUF/resolve/65a42de1148dbed2297e922b5dbc7d9b70c36578/"      # MIT
LAYOUT = "https://huggingface.co/PaddlePaddle/PP-DocLayout_plus-L/resolve/aa52b8528c84f9b1a34ac3a88fe0e576edb9d11d/"      # Apache-2.0
HS_DATEIEN = [
    (LLAMA + "llama-b13655-bin-win-vulkan-x64.zip", 31158741, "61fe6f444d2e2e818a89f4b61a2f549ea5ecda89ad79062b342c6be85e4590e9"),      # für Prozessor und Vulkan
    (LAYOUT + "config.json", 6074, "adc92346e7ecc5d54dc9ed224c754c9237f56e5d88b0c9208db08cb315d66c09"),
    (LAYOUT + "inference.yml", 1838, "d60f782a16f96afb27e8280399899a94c3e9ffc694ffb2f913ea00af1c522f1e"),
    (LAYOUT + "inference.json", 1081621, "99bd09c0a1b9e88d35c65c305b91711d98055fc94b4a6eecd50da02e04729384"),
    (LAYOUT + "inference.pdiparams", 129307978, "24ca3e2e442164505e250deef59f7ee9a54ea12dd32875c9cd6155d959dc97da"),
    (GLM + "mmproj-GLM-OCR-Q8_0.gguf", 484403648, "9c4b58e33e316ed142eb5dcb41abec3844d3e6e5dc361ffb782c3fa9d175141f"),
    (GLM + "GLM-OCR-Q8_0.gguf", 950433408, "45bc244a6446aff850521dc41f18bc8d7105ad5f0c2c8c28af04e7cc4f4d50b1"),
]
# Nur was llama-server braucht, nicht die übrigen Programme der ZIP
QWEN_BRAUCHT = ("llama-server.exe", "llama-server-impl.dll", "llama-common.dll", "llama.dll", "mtmd.dll", "libomp.dll", "ggml", "cublas",
                "cudart", "LICENSE")
PAKETE = 2.32e9                 # Bytes: die Pakete aus grafikkarte_versionen.txt (gemessen; nur für die Anzeige)
GPU_PLATZ = 15.5e9              # so viel Platz braucht vl während des Einrichtens (danach 12,7 GB)
RESERVE = 0.5e9
VERSUCHE = 6                    # so oft hintereinander darf ein Download ohne Fortschritt abbrechen
OHNE_FENSTER = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Fehler(Exception):
    """Etwas ließ sich nicht laden; der Text ist für den Nutzer"""


class Abgebrochen(Exception):
    pass


def menge(b, einheit=None):
    """415e6 -> "415 MB", 10.1e9 -> "10 GB", 1.24e9 -> "1,2 GB"; mit einheit in genau dieser, ohne sie zu nennen"""
    if einheit is None:
        einheit = "GB" if b >= 0.9995e9 else "MB"
        return f"{menge(b, einheit)} {einheit}"
    if einheit == "MB":
        return f"{b / 1e6:.0f}"
    return komma(b / 1e9, 0 if b >= 9.95e9 else 1)


def von(da, alles):
    """"120 von 415 MB" """
    einheit = "GB" if alles >= 0.9995e9 else "MB"
    return T("{da} von {alles} {einheit}", da=menge(da, einheit), alles=menge(alles, einheit), einheit=einheit)


# ---------------------------------------------------------------------------------------- Was gibt es, was fehlt
def katalog():
    """teile.json -> {"folien": {"url", "groesse", "sha256", "platz"}, "formeln": …}; ohne die Datei (Entwicklungsordner) leer"""
    try:
        d = json.loads(Path(os.environ.get("PDF_OCR_TEILE") or HERE / "teile.json").read_text(encoding="utf-8"))
        return {k: d[k] for k in ("folien", "formeln") if {"url", "groesse", "sha256", "platz"} <= set(d.get(k) or ())}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def grafikkarte():
    """(Name, Speicher in GB) der ersten NVIDIA-Grafikkarte, oder None"""
    for exe in (Path(os.environ.get("SystemRoot") or "C:/Windows") / "System32" / "nvidia-smi.exe", shutil.which("nvidia-smi")):
        if exe and Path(exe).is_file():
            try:
                r = subprocess.run([str(exe), "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"], capture_output=True, text=True,
                                   timeout=20, creationflags=OHNE_FENSTER)
                name, mib = r.stdout.strip().splitlines()[0].rsplit(",", 1)
                return name.strip().removeprefix("NVIDIA ").removeprefix("GeForce "), float(mib) / 1024
            except (OSError, ValueError, IndexError, subprocess.SubprocessError):
                pass
    return None


def beigelegt():
    """Das Python, das mit dem Folienmodus kommt (nicht die venv eines Entwicklungsordners)"""
    return (HERE / "paddle" / "python.exe").is_file()


def ladbar(name):
    """Lässt sich der Teil hier dazuladen? (Ob er fehlt, weiß folienmodus.py; ob es eine Grafikkarte gibt, grafikkarte())"""
    if name in ("vl", "hs"):
        return (name == "hs" or (HERE / "grafikkarte_versionen.txt").is_file()) and (beigelegt() or "folien" in katalog())
    return name in katalog()


def _qwen_name(url):
    return url.rsplit("/", 1)[1]


def groesse(name):
    """So viele Bytes lädt der Teil"""
    if name == "vl":
        return int(PAKETE + sum(g for _, g, _ in QWEN_DATEIEN))
    if name == "hs":
        return sum(g for _, g, _ in HS_DATEIEN)
    return katalog().get(name, {}).get("groesse", 0)


def fehlend(name):
    """So viele Bytes davon fehlen noch, wenn ein früherer Download unterbrochen wurde"""
    try:
        if name == "vl":
            q = (GPU if GPU.is_dir() else GPU_NEU) / "qwen.neu"
            return groesse(name) - sum(p.stat().st_size for p in q.glob("*") if p.suffix in (".teil", ".gguf"))
        if name == "hs":
            return groesse(name) - sum(p.stat().st_size for p in HANDSCHRIFT_NEU.rglob("*") if p.suffix in (".teil", ".gguf", ".pdiparams"))
        return groesse(name) - (LADEN / f"{name}.zip.teil").stat().st_size
    except OSError:
        return groesse(name)


# ---------------------------------------------------------------------------------------- Laden
def _kontext():
    """Zertifikate aus Windows und die mitgelieferte Liste von Mozilla: Ein frisches Windows holt manches Stammzertifikat erst, wenn eines
    seiner eigenen Programme es braucht"""
    k = ssl.create_default_context()
    listen = [Path(getattr(sys, "_MEIPASS", HERE)) / "cacert.pem", HERE / "paddle/Lib/site-packages/certifi/cacert.pem"]
    for p in listen:
        if p.is_file():
            k.load_verify_locations(str(p))
            break
    return k


def _grund(e):
    """Fehler beim Laden in Worten"""
    if isinstance(e, urllib.error.HTTPError):
        return T("Der Server antwortet mit Fehler {code}.", code=e.code)
    if isinstance(e, OSError) and e.errno == 28:
        return T("Die Festplatte ist voll.")
    if isinstance(e, (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, ssl.SSLError)):
        return T("Die Internetverbindung ist unterbrochen.")
    return str(e)


def _warte(sekunden, abbruch):
    ende = time.monotonic() + sekunden
    while time.monotonic() < ende:
        if abbruch():
            raise Abgebrochen
        time.sleep(0.1)


def _summe(p, abbruch):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while b := f.read(1 << 22):
            if abbruch():
                raise Abgebrochen
            h.update(b)
    return h.hexdigest()


def hole(url, ziel, groesse, sha, melde, abbruch):
    """Datei laden, melde(Bytes) laufend. Bis sie geprüft ist, heißt sie "….teil"; ein vorhandener Rest wird fortgesetzt."""
    teil = ziel.with_name(ziel.name + ".teil")
    if ziel.is_file() and ziel.stat().st_size == groesse:
        melde(groesse)
        return
    ziel.parent.mkdir(parents=True, exist_ok=True)
    vergeblich, falsch, kontext = 0, 0, _kontext()
    while True:
        da = anfang = teil.stat().st_size if teil.is_file() else 0
        grund = T("Die Internetverbindung ist unterbrochen.")
        if da < groesse:
            try:
                r = urllib.request.Request(url, headers={"User-Agent": "PDF-OCR", **({"Range": f"bytes={da}-"} if da else {})})
                with urllib.request.urlopen(r, timeout=30, context=kontext) as quelle, open(teil, "ab" if da and quelle.status == 206 else "wb") as f:
                    da = f.tell()
                    while da < groesse and (b := quelle.read(1 << 18)):
                        if abbruch():
                            raise Abgebrochen
                        f.write(b)
                        da += len(b)
                        melde(da)
            except urllib.error.HTTPError as e:
                if e.code in (403, 404, 410):
                    raise Fehler(T("{name} gibt es auf dem Server nicht mehr (Fehler {code}).", name=ziel.name, code=e.code)) from e
                grund = _grund(e)
            except (OSError, http.client.HTTPException) as e:
                grund = _grund(e)
                if isinstance(e, OSError) and e.errno == 28:
                    raise Fehler(T("Dieses Laufwerk (FAT32) kann keine Dateien über 4 GB speichern: bitte den Programmordner auf ein anderes legen.")
                                 if da > 4.29e9 else grund) from e
        if da >= groesse:
            if da == groesse and _summe(teil, abbruch) == sha:
                teil.replace(ziel)
                return
            teil.unlink()                               # beschädigt: noch einmal von vorn
            falsch += 1
            if falsch == 2:
                raise Fehler(T("{name} kommt beschädigt an (falsche Prüfsumme).", name=ziel.name))
            continue
        vergeblich = 0 if da > anfang else vergeblich + 1
        if vergeblich == VERSUCHE:
            raise Fehler(grund)
        _warte(min(2 ** vergeblich, 15), abbruch)


def _platz(noetig):
    frei = shutil.disk_usage(HERE).free
    if frei < noetig + RESERVE:
        raise Fehler(T("Zu wenig Platz auf der Festplatte: {noetig} nötig, {frei} frei.", noetig=menge(noetig + RESERVE), frei=menge(frei)))


def _beharrlich(tun, versuche=40):
    """Umbenennen scheitert unter Windows, solange der Virenscanner eine frische Datei noch offen hält"""
    for versuch in range(versuche):
        try:
            return tun()
        except PermissionError:
            if versuch == versuche - 1:
                raise
            time.sleep(0.5)


def _weg(ordner):
    shutil.rmtree(ordner, ignore_errors=True)


def _einsetzen(quelle, ziel):
    """quelle an die Stelle von ziel schieben (gleiches Laufwerk); gibt es den Ordner schon, seinen Inhalt hinein"""
    if quelle.is_dir() and ziel.is_dir():
        for p in list(quelle.iterdir()):
            _einsetzen(p, ziel / p.name)
        quelle.rmdir()
    else:
        ziel.parent.mkdir(parents=True, exist_ok=True)
        _beharrlich(lambda: os.replace(quelle, ziel))


def _lade_zip(name, melde, abbruch):
    """folien, formeln: ZIP laden, daneben entpacken, einsetzen"""
    k = katalog()[name]
    archiv, neu = LADEN / f"{name}.zip", LADEN / f"{name}.neu"
    alles = k["groesse"]
    _platz(fehlend(name) + k["platz"])
    hole(k["url"], archiv, alles, k["sha256"], lambda da: melde(T("wird geladen: {stand}", stand=von(da, alles)), da / alles * 0.8), abbruch)
    _weg(neu)
    with zipfile.ZipFile(archiv) as z:
        eintraege = z.infolist()
        if (lang := len(str(HERE)) + 1 + max(len(i.filename) for i in eintraege)) > 259:
            raise Fehler(T("Der Pfad des Programmordners ist zu lang (Windows erlaubt 259 Zeichen, nötig wären {n}): bitte einen kürzeren "
                           "wählen.", n=lang))
        summe, da, zuletzt = sum(i.file_size for i in eintraege) or 1, 0, -1
        for i in eintraege:
            if abbruch():
                raise Abgebrochen
            z.extract(i, neu)
            da += i.file_size
            if (p := da * 100 // summe) != zuletzt:
                zuletzt = p
                melde(T("wird entpackt: {prozent}", prozent=prozent(p / 100)), 0.8 + 0.2 * da / summe)
    for p in list(neu.iterdir()):
        _einsetzen(p, HERE / p.name)
    _weg(neu)
    archiv.unlink()


# ---------------------------------------------------------------------------------------- Handschrift mit Grafikkarte
STARTPROBE = ("import sys, paddle, paddleocr; "
              "sys.exit(not paddle.device.is_compiled_with_cuda() or paddle.device.cuda.device_count() < 1)")


def _laufen(befehl, abbruch, zeile=None, **umgebung):
    """Programm ohne Fenster ausführen, jede Ausgabezeile an zeile(). -> (Rückgabewert, letzte Zeilen)"""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "PIP_"))}
    p = subprocess.Popen([str(b) for b in befehl], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", env={**env, **umgebung}, cwd=HERE, creationflags=OHNE_FENSTER)
    fertig = threading.Event()

    def wache():                                        # während pip still einrichtet, kommt minutenlang keine Zeile
        while not fertig.wait(0.2):
            if abbruch():
                p.kill()
                return
    threading.Thread(target=wache, daemon=True).start()
    letzte = []
    try:
        for z in p.stdout:
            if z.strip() and not z.startswith("Progress "):
                letzte = letzte[-11:] + [z.strip()]
            if zeile:
                zeile(z)
        p.wait()
    finally:
        fertig.set()
        if p.poll() is None:
            p.kill()
    if abbruch():
        raise Abgebrochen
    return p.returncode, letzte


def _python(umgebung):
    return next((c for c in (umgebung / "Scripts" / "python.exe", umgebung / "python.exe") if c.is_file()), None)


def _python_anlegen(ziel, abbruch):
    """Das beigelegte Python nach ziel, ohne seine Pakete, aber mit pip. python312._pth hält es von allem fern, was sonst auf dem Rechner
    ist; der Ordner lässt sich verschieben. Im Entwicklungsordner ist "paddle" eine venv, dann entsteht noch eine."""
    quelle = HERE / "paddle"
    if not beigelegt():
        venv = quelle / "Scripts" / "python.exe"
        if not venv.is_file() or _laufen([venv, "-m", "venv", ziel], abbruch)[0]:
            raise Fehler(T("Zuerst wird PaddleOCR gebraucht (Genauigkeit „Maximal“)."))
        return
    ziel.mkdir(exist_ok=True)
    for f in quelle.iterdir():
        if f.is_file() and f.name != "python.exe":
            shutil.copy2(f, ziel)
    shutil.copytree(quelle / "DLLs", ziel / "DLLs", dirs_exist_ok=True)
    shutil.copytree(quelle / "Lib", ziel / "Lib", dirs_exist_ok=True,
                    ignore=lambda ordner, _: ["site-packages"] if Path(ordner) == quelle / "Lib" else [])
    for p in (quelle / "Lib" / "site-packages").iterdir():
        if p.name == "pip" or p.name.startswith("pip-"):
            shutil.copytree(p, ziel / "Lib" / "site-packages" / p.name, dirs_exist_ok=True)
    shutil.copy2(quelle / "python.exe", ziel)           # zuletzt: Ist es da, ist die Kopie vollständig


def _pakete(python, melde, abbruch):
    """Genau die getesteten Pakete; was schon da ist, lässt pip stehen. melde(Bytes) während des Ladens, melde(None) beim Einrichten"""
    fertig, laufend = 0.0, 0.0
    einheit = {"kB": 1e3, "MB": 1e6, "GB": 1e9, "bytes": 1}

    def zeile(z):
        nonlocal fertig, laufend
        if m := re.match(r"Progress (\d+) of (\d+)", z):
            laufend = int(m[1])
        elif m := re.search(r"(Downloading|Using cached) .*\(([\d.]+) (kB|MB|GB|bytes)\)", z):
            fertig += laufend                           # die Datei davor ist fertig geladen
            laufend = 0.0
            if m[1] == "Using cached":
                fertig += float(m[2]) * einheit[m[3]]
        elif "Installing collected packages" in z:
            return melde(None)
        melde(min(fertig + laufend, PAKETE))
    code, letzte = _laufen([python, "-I", "-X", "utf8", "-m", "pip", "install", "--no-input", "--disable-pip-version-check", "--progress-bar", "raw",
                            "--cache-dir", LADEN / "pip", "-r", HERE / "grafikkarte_versionen.txt"], abbruch, zeile)
    if code:
        grund = next((z for z in reversed(letzte) if z.startswith("ERROR")), letzte[-1] if letzte else f"Rückgabe {code}")
        raise Fehler(T("Die Pakete für die Grafikkarte ließen sich nicht laden: {grund}", grund=grund[:300]))


def _modell_da(ordner, dateien):
    return (ordner / "llama-server.exe").is_file() and all((ordner / _qwen_name(u)).is_file() for u, *_ in dateien if u.endswith(".gguf"))


def _modell_laden(dateien, neu, melde, abbruch):
    """llama.cpp (aus ihren ZIPs nur, was der Server braucht) und die Dateien eines Modells in den Ordner neu, das Layoutmodell nach neu\\layout"""
    neu.mkdir(parents=True, exist_ok=True)
    da = 0
    for url, groesse, sha in dateien:
        name = _qwen_name(url)
        merker = neu / (name + ".entpackt")
        if not merker.exists():
            hole(url, neu / ("layout" if url.startswith(LAYOUT) else "") / name, groesse, sha, lambda b, da=da: melde(da + b), abbruch)
            if name.endswith(".zip"):
                with zipfile.ZipFile(neu / name) as z:
                    for i in z.infolist():
                        if not i.is_dir() and Path(i.filename).name.startswith(QWEN_BRAUCHT):
                            ziel = neu / ("vulkan" if "vulkan" in i.filename else "") / Path(i.filename).name        # (eigener Ordner: hs_leser.VULKAN)
                            ziel.parent.mkdir(exist_ok=True)
                            with z.open(i) as quelle, open(ziel, "wb") as f:
                                shutil.copyfileobj(quelle, f, 1 << 20)
                (neu / name).unlink()
                merker.touch()
        da += groesse
        melde(da)


def _lade_handschrift(melde, abbruch):
    """hs: llama.cpp, Layoutmodell und GLM-OCR, dann eine Probe. Sie entscheidet auch, ob die Grafikeinheit liest (hs_leser.py, geraet.json)"""
    alles = groesse("hs")
    _platz(fehlend("hs") + 0.2e9)
    _modell_laden(HS_DATEIEN, HANDSCHRIFT_NEU, lambda da: melde(T("wird geladen: {stand}", stand=von(da, alles)), da / alles * 0.95), abbruch)
    melde(T("Probe: Prozessor oder Grafikeinheit …"), 0.96)
    for p in HANDSCHRIFT_NEU.glob("*.entpackt"):
        p.unlink()
    leser = next(p for p in (HERE / "quellcode" / "hs_leser.py", HERE / "hs_leser.py") if p.is_file())
    code, letzte = _laufen([folienmodus.paddle_python(), "-I", "-X", "utf8", leser, HANDSCHRIFT_NEU, folienmodus.hs_faeden(), "--probe"], abbruch,
                           PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True")
    if code:
        raise Fehler(T("Die Probe ist gescheitert. Meist fehlt Arbeitsspeicher (nötig sind 4 GB frei): andere Programme schließen und noch einmal versuchen.")
                     + (f" ({letzte[-1][:200]})" if letzte else ""))
    _einsetzen(HANDSCHRIFT_NEU, HANDSCHRIFT)


def _lade_grafikkarte(melde, abbruch):
    """vl: Python kopieren, Pakete, Qwen, Probe. War es vor Version 1.2.0 schon eingerichtet, fehlt nur Qwen."""
    if not (karte := grafikkarte()):
        raise Fehler(T("Keine NVIDIA-Grafikkarte gefunden. Ist eine eingebaut, fehlt ihr Treiber (nvidia.com)."))
    ordner = GPU if _python(GPU) else GPU_NEU
    alles = groesse("vl")
    _platz(GPU_PLATZ if ordner == GPU_NEU else fehlend("vl") - PAKETE + 1e9)

    def stand(da):
        melde(T("wird geladen: {stand}", stand=von(da, alles)), da / alles * 0.95)
    if not _python(ordner):
        melde(T("wird vorbereitet …"), 0.0)
        _python_anlegen(ordner, abbruch)
    python = _python(ordner)
    if _laufen([python, "-I", "-c", "pass"], abbruch)[0]:
        raise Fehler(T("Der Ordner „{name}“ gehört zu einem anderen Rechner oder ist beschädigt: bitte löschen und noch einmal versuchen.",
                       name=ordner.name))
    if _laufen([python, "-I", "-X", "utf8", "-c", STARTPROBE], abbruch)[0]:
        _pakete(python, lambda da: melde(T("Pakete werden eingerichtet (einige Minuten) …"), PAKETE / alles * 0.95) if da is None else stand(da), abbruch)
        code, letzte = _laufen([python, "-I", "-X", "utf8", "-c", STARTPROBE], abbruch)
        if code:
            raise Fehler(T("Die Grafikkarte lässt sich nicht nutzen. Meist ist ihr Treiber zu alt: den aktuellen von nvidia.com installieren.")
                         + (f" ({letzte[-1][:200]})" if letzte else ""))
        _weg(LADEN / "pip")
    if not _modell_da(ordner / "qwen", QWEN_DATEIEN):
        _modell_laden(QWEN_DATEIEN, ordner / "qwen.neu", lambda da: stand(PAKETE + da), abbruch)
        _einsetzen(ordner / "qwen.neu", ordner / "qwen")
    melde(T("Probe auf der Grafikkarte …"), 0.96)
    q = ordner / "qwen"
    leser = next(p for p in (HERE / "quellcode" / "vl_leser.py", HERE / "vl_leser.py") if p.is_file())
    code, letzte = _laufen([python, "-I", "-X", "utf8", leser, "--probe", "--qwen", q / "llama-server.exe",
                            *(q / _qwen_name(u) for u, *_ in reversed(QWEN_DATEIEN) if u.endswith(".gguf"))], abbruch,
                           PADDLE_PDX_CACHE_HOME=str(ordner / "modelle"))
    if code:
        raise Fehler(T("Die Probe auf der Grafikkarte ist gescheitert. Belegt ein anderes Programm ihren Speicher, bitte schließen und noch einmal "
                       "versuchen (nötig sind 9 GB, die {karte} hat {gb}).", karte=karte[0], gb=round(karte[1])) + (f" ({letzte[-1][:200]})" if letzte else ""))
    if ordner == GPU_NEU:
        _einsetzen(GPU_NEU, GPU)


def lade(name, melde, abbruch=lambda: False):
    """Teil laden und einsetzen (dauert; im eigenen Thread aufrufen). melde(Text, Anteil 0…1). Fehler: Fehler, Abgebrochen"""
    try:
        if name == "vl":
            _lade_grafikkarte(melde, abbruch)
        elif name == "hs":
            _lade_handschrift(melde, abbruch)
        else:
            _lade_zip(name, melde, abbruch)
    except (OSError, zipfile.BadZipFile) as e:
        raise Fehler(T("Der Programmordner ist schreibgeschützt.") if isinstance(e, PermissionError) else _grund(e)) from e
    finally:
        try:
            LADEN.rmdir()                               # nur, wenn er leer ist
        except OSError:
            pass


# ---------------------------------------------------------------------------------------- Entfernen
def ordner(name):
    """Ordner eines geladenen Moduls. Leer, wenn es fehlt oder nicht zu diesem Programmordner gehört (Umgebungsvariablen, die venv „paddle“
    eines Entwicklungsordners): Dann gibt es hier nichts zu entfernen."""
    modelle = HERE / "paddle" / "modelle" / "official_models"
    return [p for p in {"folien": [HERE / "paddle"] if beigelegt() else [], "vl": [GPU], "hs": [HANDSCHRIFT],
                        "formeln": [modelle / m for m in folienmodus.FORMEL_MODELLE] if beigelegt() else []}[name] if p.is_dir()]


def abhaengige(name):
    """Geladene Module, die ohne name nicht gehen"""
    return [n for n in NAMEN if name in BRAUCHT[n] and ordner(n)]


def belegt(name):
    """So viele Bytes gibt das Entfernen des geladenen Moduls frei. Zählt jede Datei, das dauert bei zehntausenden etwas. Große Dateien, die
    über einen festen Link auch woanders stehen (Qwen im Entwicklungsordner), zählen nicht: Ihr Platz bleibt belegt."""
    ohne = {str(p) for p in ordner("formeln")} if name == "folien" else ()        # die Formelmodelle liegen im Ordner von PaddleOCR
    summe, stapel = 0, [str(p) for p in ordner(name)]
    while stapel:
        try:
            with os.scandir(stapel.pop()) as eintraege:
                for e in eintraege:
                    if e.is_dir(follow_symlinks=False):
                        stapel += [e.path] if e.path not in ohne else []
                    else:
                        groesse_ = e.stat(follow_symlinks=False).st_size
                        if groesse_ < 1e8 or os.stat(e.path).st_nlink == 1:
                            summe += groesse_
        except OSError:
            pass
    return summe


def entferne(name):
    """Modul und was es braucht für das Programm verschwinden lassen (sofort) -> Zahl der verschobenen Ordner. Der Platz wird erst mit
    raeume_auf() frei. Fehler, wenn noch etwas davon benutzt wird; dann bleibt alles, wie es war."""
    ENTFERNT.mkdir(exist_ok=True)
    fertig = []
    try:
        for quelle in [p for n in (*abhaengige(name), name) for p in ordner(n)]:
            ziel = ENTFERNT / f"{quelle.name}-{time.time_ns()}"
            _beharrlich(lambda quelle=quelle, ziel=ziel: os.replace(quelle, ziel), versuche=6)
            fertig.append((quelle, ziel))
    except OSError as e:
        for quelle, ziel in reversed(fertig):
            _beharrlich(lambda quelle=quelle, ziel=ziel: os.replace(ziel, quelle))
        raise Fehler(T("Es wird gerade benutzt. Bitte warten, bis die Erkennung fertig ist, und noch einmal versuchen.") if isinstance(e, PermissionError) else _grund(e)) from e
    return len(fertig)


def raeume_auf():
    """Löschen, was entferne() beiseitegeschoben hat, auch nach einem Programmende mittendrin; dauert bei großen Modulen eine Weile"""
    if ENTFERNT.is_dir():
        _weg(ENTFERNT)


def main(namen):
    """Teile ohne Fenster laden. -> Rückgabewert (0: alles da)"""
    if sys.stdout is None:                                  # PDF-OCR.exe hat keine Konsole
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    else:
        sys.stdout.reconfigure(encoding="utf-8")
    if not namen or set(namen) - set(NAMEN):
        print(", ".join(NAMEN))
        return 2
    laenge = 0

    def melde(text, anteil):
        nonlocal laenge
        print("\r  " + text.ljust(laenge), end="", flush=True)
        laenge = len(text)
    for name in namen:
        print(T(NAMEN[name]))
        try:
            lade(name, melde)
        except Fehler as e:
            print(f"\n\n  {e}\n  " + T("Noch einmal starten setzt fort, wo es aufgehört hat."))
            return 1
        print("\r  " + T("Fertig").ljust(laenge))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
