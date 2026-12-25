"""Lesedienst für Handschrift ohne NVIDIA-Grafikkarte. Läuft in der Umgebung von PaddleOCR (Ordner "paddle"): PP-DocLayout_plus-L findet auf dem
Prozessor die Textblöcke einer Seite, GLM-OCR (0,9 Milliarden Parameter, in llama.cpp) schreibt sie ab – auf der Grafikeinheit, wenn sie das kann
(über Vulkan, auch die im Prozessor eingebaute), sonst auf dem Prozessor. Was gilt, hat die Probe beim Einrichten in geraet.json festgehalten.

Aufruf:   python hs_leser.py ORDNER FÄDEN [--probe]
          ORDNER: llama-server.exe, GLM-OCR als GGUF, sein Bildteil (mmproj…) und layout\\ mit dem Layoutmodell
Protokoll wie vl_leser.py, eine JSON-Zeile je Anfrage und Antwort:
          {"layout": "seite.png"}                         -> {"id": n, "bloecke": [[Art, [x0, y0, x1, y1]], …]}
          {"lesen": n, "boxen": […], "weiter": true}      -> {"bloecke": [[Art, Box, Text], …]}; ohne "weiter" wird die Seite danach vergessen.
                                                             ("tabelle": true ändert hier nichts: GLM-OCR liest Tabellen am besten wie Text)
                                                             Einmal mit "ausgewichen": true, wenn die Grafikeinheit ausfiel und der Prozessor weiterliest
Mit --probe (teile.py): ein Probebild auf Prozessor und Grafikeinheit lesen, das Gerät wählen, {"probe": Text, "geraet": …} melden und enden
(Rückgabe 0, bei einem Fehler {"fehler": …} und 1)."""
import collections
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.append(os.path.dirname(os.path.abspath(__file__)))     # für schreiber.py (-I lässt den Ordner des Skripts weg)

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")            # eigener Kanal für Antworten
os.dup2(2, 1)                                                   # alles andere (Fortschritt, Warnungen) -> stderr
sys.stdout = sys.stderr

ORDNER, FAEDEN = Path(sys.argv[1]).absolute(), sys.argv[2]
LAYOUT, SCHWELLE = "PP-DocLayout_plus-L", 0.3
GEMERKT_MAX = 32                                                # so viele Seiten zwischen Layout und Lesen (Seiten laufen parallel)
# Vulkan liegt in einem eigenen Ordner und wird nur geladen, wenn die Grafikeinheit lesen soll: Ein fehlerhafter Treiber stört den Prozessor so nicht. Der Pfad
# gilt ab llama-server.exe (llama.cpp liest ihn nicht als UTF-8). Ohne COOPMAT2, eine Erweiterung von NVIDIA: Mit ihr scheiterten von 190 Blöcken der 12. oder
# 84., ohne sie keiner (b13655)
VULKAN = {"GGML_BACKEND_PATH": "vulkan\\ggml-vulkan.dll", "GGML_VK_DISABLE_COOPMAT2": "1"}


def send(obj):
    proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proto.flush()


def vulkan_geraete():
    """Grafikeinheiten, auf denen llama.cpp rechnen kann: ["Vulkan0", …]"""
    try:
        r = subprocess.run([str(ORDNER / "llama-server.exe"), "--list-devices"], env=umgebung(VULKAN), capture_output=True, text=True, errors="replace",
                           timeout=60, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return [z.split(":")[0].strip() for z in r.stdout.splitlines() if z.strip().startswith("Vulkan") and ":" in z]
    except (OSError, subprocess.SubprocessError):
        return []


def gewaehlt():
    """Das Gerät aus geraet.json: "Vulkan0", … oder "" für den Prozessor"""
    try:
        return json.loads((ORDNER / "geraet.json").read_text(encoding="utf-8"))["geraet"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def starte(geraet, notfalls=True):
    """llama-server mit GLM-OCR auf diesem Gerät. 28 x 28 Pixel je Bildtoken. -fa on: ohne Flash Attention braucht ein großer Block auf dem Prozessor 4
    statt 2 GB und 55 statt 35 s (gleicher Text; abgestürzt ist damit nur llama.cpp mit CUDA). Fällt die Grafikeinheit aus, liest der Prozessor weiter."""
    prozessor = dict(optionen=["-t", FAEDEN, "-fa", "on", "-ngl", "0", "--device", "none", "--no-mmproj-offload"], umgebung={}, frist=600)
    grafik = dict(optionen=["-t", FAEDEN, "-fa", "on", "-ngl", "99", "--device", geraet], umgebung=VULKAN, frist=240, notfalls=prozessor if notfalls else None)
    gguf = sorted(ORDNER.glob("*.gguf"))
    bildteil = next(p for p in gguf if p.name.startswith("mmproj"))
    return Schreiber(str(ORDNER / "llama-server.exe"), str(next(p for p in gguf if p != bildteil)), str(bildteil), auftrag="Text Recognition:", kontext=4096, bild_max=2048,
                     kachel=784, **(grafik if geraet else prozessor))


def _flaeche(b):
    return max(0, b[2] - b[0]) * max(0, b[3] - b[1])


def bloecke_aus(boxen):
    """[(Art, Box)] des Layoutmodells -> Blöcke von oben nach unten: ohne Kästen, die fast ganz in einem anderen liegen (außer in Bildern: Text in einem
    Foto ist eigener Text); Formeln heißen wie bei dem Layoutmodell für die Grafikkarte"""
    out = []
    for i, (art, b) in enumerate(boxen):
        for j, (art2, c) in enumerate(boxen):
            gemeinsam = _flaeche((max(b[0], c[0]), max(b[1], c[1]), min(b[2], c[2]), min(b[3], c[3])))
            if i != j and art2 not in ("image", "chart") and gemeinsam > 0.8 * _flaeche(b) and (_flaeche(c), -j) > (_flaeche(b), -i):
                break
        else:
            out.append(["display_formula" if art == "formula" else art, [round(v) for v in b]])
    return sorted(out, key=lambda x: (x[1][1], x[1][0]))


schreiber = None
try:
    from schreiber import Schreiber, umgebung
    schreiber = starte("" if "--probe" in sys.argv[3:] else gewaehlt())     # gleich: Er lädt, während PaddlePaddle startet
    import cv2
    import numpy as np
    from paddleocr import LayoutDetection
    os.chdir(ORDNER)                                            # PaddlePaddle findet das Modell nicht, wenn im Pfad Umlaute stehen: Pfad ab hier
    layout = LayoutDetection(model_name=LAYOUT, model_dir="layout", device="cpu", threshold=SCHWELLE, cpu_threads=int(FAEDEN), enable_mkldnn=False)
    schreiber.warte()
except Exception as e:                                          # noqa: BLE001
    send({"fehler": f"GLM-OCR: {type(e).__name__}: {e}"[:500]})
    if schreiber is not None:
        schreiber.ende()
    sys.exit(1)


def layout_von(bild):
    return bloecke_aus([(b["label"], [float(v) for v in b["coordinate"]]) for b in layout.predict(bild, layout_nms=True)[0]["boxes"]])


def probe():
    """Ein Probebild auf dem Prozessor lesen und auf jeder Grafikeinheit. Die erste, die dasselbe liest, durchhält und deutlich schneller ist, liest ab
    jetzt. -> (Text, Gerät)"""
    global schreiber
    bild = np.full((620, 1100, 3), 255, np.uint8)
    for n, z in enumerate(("Probe 123", "Der Mieter zahlt die Miete", "im Voraus. Die Karte zeigt", "25 Punkte im Norden.")):
        cv2.putText(bild, z, (30, 110 + 140 * n), cv2.FONT_HERSHEY_SCRIPT_COMPLEX, 2.6, (90, 20, 20), 4, cv2.LINE_AA)
    layout_von(bild)
    zeilen = [bild[140 * n:140 * n + 150, :400 + 60 * k] for k in range(5) for n in range(4)]
    riesig = cv2.resize(bild, None, fx=1.5, fy=1.5)             # fast das größte Bild, das vorkommt (bild_max)

    def lies():
        schreiber.lies([bild[:160]])                            # warm werden (Vulkan übersetzt erst seine Rechenschritte)
        t = time.perf_counter()
        return schreiber.lies([bild])[0], time.perf_counter() - t
    text, zeit = lies()
    if "123" not in text:
        raise RuntimeError(f"unexpected text: {text[:80]!r}")
    wahl = ""
    for g in vulkan_geraete():
        schreiber.ende()
        schreiber = starte(g, notfalls=False)
        try:
            schreiber.warte()
            gelesen, dort = lies()
            if [c for c in gelesen if c.isalnum()] == [c for c in text if c.isalnum()] and dort < 0.7 * zeit and all(schreiber.lies(zeilen)) and "123" in schreiber.lies([riesig])[0]:
                wahl = g
                break
        except Exception:                                       # noqa: BLE001 – diese Grafikeinheit kann es nicht
            pass
    (ORDNER / "geraet.json").write_text(json.dumps({"geraet": wahl}), encoding="utf-8")
    return text, wahl


if "--probe" in sys.argv[3:]:
    try:
        text, geraet = probe()
        send({"probe": text, "geraet": geraet})
    except Exception as e:                                      # noqa: BLE001
        send({"fehler": f"{type(e).__name__}: {e}"[:500]})
        sys.exit(1)
    finally:
        schreiber.ende()
    sys.exit(0)
send({"bereit": True, "server": schreiber.proc.pid})

gemerkt, naechste, gemeldet = collections.OrderedDict(), 0, False              # id -> (Bild, Blöcke)
for zeile in sys.stdin:
    try:
        anfrage = json.loads(zeile)
        if "lesen" in anfrage:
            nr, boxen = anfrage["lesen"], [[round(v) for v in b] for b in anfrage.get("boxen") or []]
            bild, bloecke = gemerkt[nr] if anfrage.get("weiter") else gemerkt.pop(nr)
            antwort = {"bloecke": schreiber.schreibe(bild, [b for b in bloecke if b[1] in boxen]) if boxen else []}
            if schreiber.ausgewichen and not gemeldet:
                antwort["ausgewichen"] = gemeldet = True
            send(antwort)
            continue
        with open(anfrage["layout"], "rb") as f:                # (cv2.imread scheitert unter Windows an Pfaden mit Umlauten)
            bild = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)
        bloecke, naechste = layout_von(bild), naechste + 1
        gemerkt[naechste] = bild, bloecke
        while len(gemerkt) > GEMERKT_MAX:
            gemerkt.popitem(last=False)
        send({"id": naechste, "bloecke": bloecke})
    except Exception as e:                                      # noqa: BLE001
        send({"fehler": f"{type(e).__name__}: {e}"[:500]})
schreiber.ende()
