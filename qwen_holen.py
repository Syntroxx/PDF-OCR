"""Holt, was Qwen3.5-9B zum Lesen von Handschrift braucht (vl_leser.py --qwen), in den angegebenen Ordner – aufgerufen von
grafikkarte_einrichten.cmd:  python qwen_holen.py ZIELORDNER

  llama.cpp b13655 für Windows mit CUDA 12.4 (MIT-Lizenz, github.com/ggml-org/llama.cpp; dazu die CUDA-Bibliotheken von NVIDIA)
  Qwen3.5-9B als GGUF, auf 4 Bit verkleinert, und sein Bildteil (Apache-2.0, huggingface.co/unsloth/Qwen3.5-9B-GGUF)

Zusammen 7,7 GB. Jede Datei muss genau die getestete sein (SHA-256). Ein abgebrochener Download geht beim nächsten Start weiter; was
schon da und geprüft ist, wird nicht noch einmal geladen. Rückgabe 0, wenn alles da ist, sonst 1."""
import hashlib
import shutil
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

LLAMA = "https://github.com/ggml-org/llama.cpp/releases/download/b13655/"
QWEN = "https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/3885219b6810b007914f3a7950a8d1b469d598a5/"
DATEIEN = [  # (Adresse, Name, Größe, SHA-256)
    (LLAMA, "llama-b13655-bin-win-cuda-12.4-x64.zip", 409746945, "4a5620a87580c2fda3828a5e090689b83903b1746599db5d51f5b8053f7c876e"),
    (LLAMA, "cudart-llama-bin-win-cuda-12.4-x64.zip", 391443627, "8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6"),
    (QWEN, "mmproj-F16.gguf", 918166080, "f70dc3509053962b0d0d3ee8a7eacebf5d60aa560cad78254ae8698516ae029f"),
    (QWEN, "Qwen3.5-9B-UD-Q4_K_XL.gguf", 5966095584, "6f5d30666c2d8ae16a306e616d95341dcf3cc46810df84d7e6f5a7d1e4c1b293"),
]
# Nur was llama-server braucht, nicht die übrigen Programme der ZIP
BRAUCHT = ("llama-server.exe", "llama-server-impl.dll", "llama-common.dll", "llama.dll", "mtmd.dll", "libomp.dll", "ggml", "cublas", "cudart",
           "LICENSE")
VERSUCHE = 6


def summe(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while b := f.read(1 << 24):
            h.update(b)
    return h.hexdigest()


def lade(url, ziel, groesse):
    """Nach ziel laden; was von einem früheren Versuch da ist, wird fortgesetzt"""
    da = ziel.stat().st_size if ziel.exists() else 0
    if da >= groesse:
        return
    r = urllib.request.Request(url, headers={"User-Agent": "PDF-OCR", **({"Range": f"bytes={da}-"} if da else {})})
    with urllib.request.urlopen(r, timeout=60) as quelle, open(ziel, "ab" if da and quelle.status == 206 else "wb") as f:
        da, gemeldet = f.tell(), -1
        while b := quelle.read(1 << 20):
            f.write(b)
            da += len(b)
            if (p := da * 100 // groesse) != gemeldet and p % 5 == 0:
                gemeldet = p
                print(f"\r  {ziel.name.removesuffix('.teil')}: {p} % von {groesse / 1e9:.1f} GB ", end="", flush=True)
    print()


def hole(basis, name, groesse, sha, ordner):
    ziel, teil = ordner / name, ordner / (name + ".teil")
    if ziel.exists() and ziel.stat().st_size == groesse:
        return ziel                                     # (umbenannt wird erst nach bestandener Prüfung)
    for versuch in range(VERSUCHE):
        try:
            lade(basis + name, teil, groesse)
            if teil.stat().st_size == groesse and summe(teil) == sha:
                teil.replace(ziel)
                return ziel
            print("  Die Prüfsumme stimmt nicht - die Datei wird neu geladen.")
            teil.unlink()
        except (OSError, urllib.error.URLError) as e:
            print(f"\n  Verbindung unterbrochen ({e}) - Versuch {versuch + 2} von {VERSUCHE} ...")
            time.sleep(5)
    raise RuntimeError(f"{name} ließ sich nicht laden")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ordner = Path(sys.argv[1])
    ordner.mkdir(parents=True, exist_ok=True)
    frei, noetig = shutil.disk_usage(ordner).free, sum(d[2] for d in DATEIEN) + 2e9
    if not (ordner / DATEIEN[3][1]).exists() and frei < noetig:
        raise RuntimeError(f"zu wenig freier Speicherplatz ({frei / 1e9:.0f} GB, nötig {noetig / 1e9:.0f} GB)")
    fertig = ordner / "llama-server.exe"
    for basis, name, groesse, sha in DATEIEN:
        if name.endswith(".zip"):
            merker = ordner / (name + ".entpackt")
            if merker.exists() and (fertig.exists() or name.startswith("cudart")):
                continue
            with zipfile.ZipFile(hole(basis, name, groesse, sha, ordner)) as z:
                for eintrag in z.infolist():
                    if not eintrag.is_dir() and Path(eintrag.filename).name.startswith(BRAUCHT):
                        with z.open(eintrag) as quelle, open(ordner / Path(eintrag.filename).name, "wb") as f:
                            shutil.copyfileobj(quelle, f, 1 << 20)
            (ordner / name).unlink()
            merker.touch()
        else:
            hole(basis, name, groesse, sha, ordner)
    print("Qwen ist vollständig.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, zipfile.BadZipFile) as fehler:
        print(f"Qwen ließ sich nicht einrichten: {fehler}")
        sys.exit(1)
