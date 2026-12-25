"""Reader service for handwriting without an NVIDIA graphics card. Runs in the environment of PaddleOCR (folder "paddle"): PP-DocLayout_plus-L
finds the text blocks of a page on the processor, GLM-OCR (0.9 billion parameters, in llama.cpp) transcribes them, on the graphics unit if that
is able to (via Vulkan, including one built into the processor), otherwise on the processor. The trial during setup has recorded in geraet.json
which one it is.

Usage:    python hw_reader.py FOLDER THREADS [--probe]
          FOLDER: llama-server.exe, GLM-OCR as GGUF, its vision part (mmproj…) and layout\\ with the layout model
Protocol as in vl_reader.py, one line of JSON per request and answer:
          {"layout": "page.png"}                          -> {"id": n, "blocks": [[kind, [x0, y0, x1, y1]], …]}
          {"read": n, "boxes": […], "more": true}         -> {"blocks": [[kind, box, text], …]}; without "more" the page is forgotten afterwards.
                                                             ("table": true changes nothing here: GLM-OCR reads tables best as text)
                                                             Once with "fell_back": true if the graphics unit failed and the processor continues
With --probe (modules.py): read a sample image on the processor and the graphics unit, choose the device, report {"probe": text, "device": …}
and end (return code 0, or {"error": …} and 1 after an error)."""
import collections
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.append(os.path.dirname(os.path.abspath(__file__)))     # for transcriber.py (-I leaves out the folder of the script)

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")            # own channel for answers
os.dup2(2, 1)                                                   # everything else (progress, warnings) -> stderr
sys.stdout = sys.stderr

FOLDER, THREADS = Path(sys.argv[1]).absolute(), sys.argv[2]
LAYOUT, THRESHOLD = "PP-DocLayout_plus-L", 0.3
REMEMBERED_MAX = 32                                                # so many pages between layout and reading (pages run in parallel)
# Vulkan is in a folder of its own and is only loaded if the graphics unit is to read: this way a faulty driver does not disturb the processor. The path
# is relative to llama-server.exe (llama.cpp does not read it as UTF-8). Without COOPMAT2, an NVIDIA extension: with it, the 12th or 84th of 190 blocks
# failed, without it none (b13655)
VULKAN = {"GGML_BACKEND_PATH": "vulkan\\ggml-vulkan.dll", "GGML_VK_DISABLE_COOPMAT2": "1"}


def send(obj):
    proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proto.flush()


def vulkan_devices():
    """Graphics units llama.cpp can calculate on: ["Vulkan0", …]"""
    try:
        r = subprocess.run([str(FOLDER / "llama-server.exe"), "--list-devices"], env=environment(VULKAN), capture_output=True, text=True, errors="replace",
                           timeout=60, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return [z.split(":")[0].strip() for z in r.stdout.splitlines() if z.strip().startswith("Vulkan") and ":" in z]
    except (OSError, subprocess.SubprocessError):
        return []


def chosen_device():
    """The device from geraet.json: "Vulkan0", … or "" for the processor"""
    try:
        return json.loads((FOLDER / "geraet.json").read_text(encoding="utf-8"))["geraet"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def start(device, fallback=True):
    """llama-server with GLM-OCR on this device. 28 x 28 pixels per image token. -fa on: without flash attention, a large block on the processor needs 4
    instead of 2 GB and 55 instead of 35 s (same text; only llama.cpp with CUDA crashed with it). If the graphics unit fails, the processor continues."""
    processor = dict(options=["-t", THREADS, "-fa", "on", "-ngl", "0", "--device", "none", "--no-mmproj-offload"], environment={}, time_limit=600)
    graphics = dict(options=["-t", THREADS, "-fa", "on", "-ngl", "99", "--device", device], environment=VULKAN, time_limit=240, fallback=processor if fallback else None)
    gguf = sorted(FOLDER.glob("*.gguf"))
    vision_part = next(p for p in gguf if p.name.startswith("mmproj"))
    return Transcriber(str(FOLDER / "llama-server.exe"), str(next(p for p in gguf if p != vision_part)), str(vision_part), task="Text Recognition:", context=4096, image_max=2048,
                     tile=784, **(graphics if device else processor))


def _area(b):
    return max(0, b[2] - b[0]) * max(0, b[3] - b[1])


def blocks_from(boxes):
    """[(kind, box)] of the layout model -> blocks from top to bottom: without boxes that are almost completely inside another one (except in images: text
    in a photo is text of its own); formulas are named as by the layout model for the graphics card"""
    out = []
    for i, (kind, b) in enumerate(boxes):
        for j, (kind2, c) in enumerate(boxes):
            shared = _area((max(b[0], c[0]), max(b[1], c[1]), min(b[2], c[2]), min(b[3], c[3])))
            if i != j and kind2 not in ("image", "chart") and shared > 0.8 * _area(b) and (_area(c), -j) > (_area(b), -i):
                break
        else:
            out.append(["display_formula" if kind == "formula" else kind, [round(v) for v in b]])
    return sorted(out, key=lambda x: (x[1][1], x[1][0]))


transcriber = None
try:
    from transcriber import Transcriber, environment
    transcriber = start("" if "--probe" in sys.argv[3:] else chosen_device())     # right away: it loads while PaddlePaddle starts
    import cv2
    import numpy as np
    from paddleocr import LayoutDetection
    os.chdir(FOLDER)                                            # PaddlePaddle does not find the model if the path contains umlauts: path from here on
    layout = LayoutDetection(model_name=LAYOUT, model_dir="layout", device="cpu", threshold=THRESHOLD, cpu_threads=int(THREADS), enable_mkldnn=False)
    transcriber.wait_ready()
except Exception as e:                                          # noqa: BLE001
    send({"error": f"GLM-OCR: {type(e).__name__}: {e}"[:500]})
    if transcriber is not None:
        transcriber.close()
    sys.exit(1)


def layout_of(image):
    return blocks_from([(b["label"], [float(v) for v in b["coordinate"]]) for b in layout.predict(image, layout_nms=True)[0]["boxes"]])


def probe():
    """Read a sample image on the processor and on every graphics unit. The first one that reads the same, keeps going and is clearly faster reads from
    now on. -> (text, device)"""
    global transcriber
    image = np.full((620, 1100, 3), 255, np.uint8)
    for n, z in enumerate(("Probe 123", "Der Mieter zahlt die Miete", "im Voraus. Die Karte zeigt", "25 Punkte im Norden.")):
        cv2.putText(image, z, (30, 110 + 140 * n), cv2.FONT_HERSHEY_SCRIPT_COMPLEX, 2.6, (90, 20, 20), 4, cv2.LINE_AA)
    layout_of(image)
    lines = [image[140 * n:140 * n + 150, :400 + 60 * k] for k in range(5) for n in range(4)]
    huge = cv2.resize(image, None, fx=1.5, fy=1.5)             # almost the largest image that occurs (image_max)

    def read():
        transcriber.read([image[:160]])                            # warm up (Vulkan first compiles its calculation steps)
        t = time.perf_counter()
        return transcriber.read([image])[0], time.perf_counter() - t
    text, seconds = read()
    if "123" not in text:
        raise RuntimeError(f"unexpected text: {text[:80]!r}")
    choice = ""
    for g in vulkan_devices():
        transcriber.close()
        transcriber = start(g, fallback=False)
        try:
            transcriber.wait_ready()
            read_text, seconds_there = read()
            if [c for c in read_text if c.isalnum()] == [c for c in text if c.isalnum()] and seconds_there < 0.7 * seconds and all(transcriber.read(lines)) and "123" in transcriber.read([huge])[0]:
                choice = g
                break
        except Exception:                                       # noqa: BLE001 – this graphics unit cannot do it
            pass
    (FOLDER / "geraet.json").write_text(json.dumps({"geraet": choice}), encoding="utf-8")
    return text, choice


if "--probe" in sys.argv[3:]:
    try:
        text, device = probe()
        send({"probe": text, "device": device})
    except Exception as e:                                      # noqa: BLE001
        send({"error": f"{type(e).__name__}: {e}"[:500]})
        sys.exit(1)
    finally:
        transcriber.close()
    sys.exit(0)
send({"ready": True, "server": transcriber.proc.pid})

remembered, latest_id, reported = collections.OrderedDict(), 0, False              # id -> (image, blocks)
for line in sys.stdin:
    try:
        request = json.loads(line)
        if "read" in request:
            nr, boxes = request["read"], [[round(v) for v in b] for b in request.get("boxes") or []]
            image, blocks = remembered[nr] if request.get("more") else remembered.pop(nr)
            answer = {"blocks": transcriber.transcribe(image, [b for b in blocks if b[1] in boxes]) if boxes else []}
            if transcriber.fell_back and not reported:
                answer["fell_back"] = reported = True
            send(answer)
            continue
        with open(request["layout"], "rb") as f:                # (cv2.imread fails on Windows with paths that contain umlauts)
            image = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)
        blocks, latest_id = layout_of(image), latest_id + 1
        remembered[latest_id] = image, blocks
        while len(remembered) > REMEMBERED_MAX:
            remembered.popitem(last=False)
        send({"id": latest_id, "blocks": blocks})
    except Exception as e:                                      # noqa: BLE001
        send({"error": f"{type(e).__name__}: {e}"[:500]})
transcriber.close()
