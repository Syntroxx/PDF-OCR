"""Reader service for handwriting and formulas without an NVIDIA graphics card. Runs in the environment of PaddleOCR (folder "paddle"): PP-DocLayout_plus-L
finds the text blocks of a page on the processor, GLM-OCR (0.9 billion parameters, in llama.cpp) transcribes them, on the graphics unit if that
is able to (via Vulkan, including one built into the processor), otherwise on the processor. The trial during setup has recorded in geraet.json
which one it is.

Usage:    python hw_reader.py FOLDER THREADS [--probe | --layout-gpu | --onnx FOLDER DEVICE]
          FOLDER: llama-server.exe, GLM-OCR as GGUF, its vision part (mmproj…) and layout\\ with the layout model
Protocol as in vl_reader.py, one line of JSON per request and answer:
          {"layout": "page.png"}                          -> {"id": n, "blocks": [[kind, [x0, y0, x1, y1]], …]}
          {"read": n, "boxes": […], "more": true}         -> {"blocks": [[kind, box, text], …]}; without "more" the page is forgotten afterwards.
                                                             ("table": true changes nothing here: GLM-OCR reads tables best as text)
          {"certain": n, "box": […]}                      -> {"certain": p, "tokens": m, "text": …}: how sure the model is of the first words of this block (0 to 1)
                                                             Once with "fell_back": true if the graphics unit failed and the processor continues
          {"formulas": "page.png"}                        -> {"formulas": [[LaTeX, score, [x0, y0, x1, y1]], …]} as from paddle_reader.py: the same model finds the formulas,
                                                             GLM-OCR reads them (2026-12-25: 0.5 to 3 instead of 10 seconds per formula, better on scans and handwriting)
A request with "to": n gets an answer with "to": n. On a graphics unit GLM-OCR reads the blocks of several requests at the same time, so the answers may
come in another order.
With --layout-gpu (readers.FormulaServiceGLM, in the environment paddle_gpu), the layout model runs on the NVIDIA graphics card.
With --onnx FOLDER DEVICE, it calculates with ONNX Runtime, as in paddle_reader.py.
With --probe (modules.py): read a sample image on the processor and the graphics unit, choose the device, report {"probe": text, "device": …}
and end (return code 0, or {"error": …} and 1 after an error)."""
import collections
import hashlib
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.append(os.path.dirname(os.path.abspath(__file__)))     # for transcriber.py (-I leaves out the folder of the script)

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")            # own channel for answers
os.dup2(2, 1)                                                   # everything else (progress, warnings) -> stderr
sys.stdout = sys.stderr

FOLDER, THREADS = Path(sys.argv[1]).absolute(), sys.argv[2]
LAYOUT, THRESHOLD = "PP-DocLayout_plus-L", 0.3
FORMULA_MIN = 0.5                                                 # minimum score of a formula region, as in paddle_reader.py
FORMULA_SCALE, FORMULA_PIXELS = 1.5, 1.5e6                        # images of formulas are enlarged, up to this size (GLM-OCR sees 1.6e6 pixels): 200 formulas from
                                                                   # an open data set, 6.8 -> 2.3 % wrong characters; twice as large: 1.9 %, but worse on real pages
FORMULA_WHOLE = 5e5                                               # larger ones (pixels at 200 dpi, about seven lines) are read line by line right away (see formulas_of)
REMEMBERED_MAX = 32                                                # so many pages between layout and reading (pages run in parallel)


writing = threading.Lock()


def send(obj):
    with writing:
        proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proto.flush()


def answer(number, action):
    """Send the result of action() with the number of its request: the model in llama-server works on several requests at the same time"""
    try:
        result = action()
    except Exception as e:                                      # noqa: BLE001
        result = {"error": f"{type(e).__name__}: {e}"[:500]}
    send({**result, **number})


def serve(work):
    """Carry out the requests from stdin. work(request) -> answer, or a function that produces it next to the other requests"""
    for line in sys.stdin:
        number = {}
        try:
            request = json.loads(line)
            number = {"to": request["to"]} if "to" in request else {}
            result = work(request)
            if callable(result):
                threading.Thread(target=answer, args=(number, result), daemon=True).start()
            else:
                send({**result, **number})
        except Exception as e:                                  # noqa: BLE001
            send({"error": f"{type(e).__name__}: {e}"[:500], **number})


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
    # --small (little memory): a smaller memory for the context, 2.4 instead of 2.8 GB; 59 of 60 pages read exactly the same, one 3 words worse
    saving = ["-ctk", "q8_0", "-ctv", "q8_0"] if "--small" in sys.argv else []
    graphics = dict(options=["-t", THREADS, "-fa", "on", "-ngl", "99", "--device", device, *saving], environment=VULKAN, time_limit=240, fallback=processor if fallback else None,
                    # next to Qwen it only reads formulas, one after the other (every further place costs 0.25 GB)
                    slots=1 if "--layout-gpu" in sys.argv else SLOTS)
    gguf = sorted(FOLDER.glob("*.gguf"))
    vision_part = next(p for p in gguf if p.name.startswith("mmproj"))
    return Transcriber(str(FOLDER / "llama-server.exe"), str(next(p for p in gguf if p != vision_part)), str(vision_part), task="Text Recognition:", context=4096, image_max=2048,
                     tile=784, **(dict(idle=20, later=True) if "--layout-gpu" in sys.argv or "--small" in sys.argv else {}), **(graphics if device else processor))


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


def load_layout():
    """The layout model. On the processor with oneDNN: the same boxes (8 pages: at most 0.01 pixels apart) in half the computing time, a page in 1 instead
    of 3 seconds. The placement pass is turned off as in paddle_reader.py; if oneDNN does not work on this computer, it goes without."""
    options = dict(model_name=LAYOUT, model_dir="layout", threshold=THRESHOLD)
    if "--layout-gpu" in sys.argv[3:]:
        return LayoutDetection(device="gpu:0", **options)
    if "--onnx" in sys.argv[3:]:                                # the same boxes (18 pages: at most 0.001 pixels apart) in 0.1 s on a graphics unit, 0.5 s on the processor
        from transcriber import onnx_engine
        folder, device = sys.argv[sys.argv.index("--onnx") + 1:][:2]
        os.environ["OMP_NUM_THREADS"] = THREADS
        try:
            sys.path.insert(0, folder)                          # onnxruntime lies next to its models
            model = LayoutDetection(**dict(options, model_dir=os.path.join(folder, LAYOUT)), **onnx_engine(device))
            model.predict(np.full((400, 300, 3), 255, np.uint8), layout_nms=True)
            return model
        except Exception as e:                                  # noqa: BLE001 – then with PaddlePaddle
            print("ONNX Runtime:", e)
    import paddle.inference as paddle_inference
    create_predictor = paddle_inference.create_predictor

    def without_placement(config):
        config.delete_pass("onednn_placement_pass")
        return create_predictor(config)
    try:
        paddle_inference.create_predictor = without_placement
        model = LayoutDetection(device="cpu", cpu_threads=int(THREADS), enable_mkldnn=True, mkldnn_cache_capacity=1, **options)
        model.predict(np.full((400, 300, 3), 255, np.uint8), layout_nms=True)
        return model
    except Exception as e:                                      # noqa: BLE001
        print("oneDNN:", e)
    finally:
        paddle_inference.create_predictor = create_predictor
    return LayoutDetection(device="cpu", cpu_threads=int(THREADS), enable_mkldnn=False, **options)


transcriber = None
try:
    from transcriber import SLOTS, VULKAN, Transcriber, give_back, vulkan_devices
    transcriber = start("" if "--probe" in sys.argv[3:] else chosen_device())     # right away: it loads while PaddlePaddle starts
    import cv2
    import numpy as np
    from paddleocr import LayoutDetection
    os.chdir(FOLDER)                                            # PaddlePaddle does not find the model if the path contains umlauts: path from here on
    layout = load_layout()
    transcriber.wait_ready()
    if "dml" in sys.argv:                                       # (the layout model calculates on the graphics unit)
        give_back()
except Exception as e:                                          # noqa: BLE001
    send({"error": f"GLM-OCR: {type(e).__name__}: {e}"[:500]})
    if transcriber is not None:
        transcriber.close()
    sys.exit(1)


found = collections.OrderedDict()                                # checksum of the image -> what the layout model has found there
finding = threading.Lock()


def layout_boxes(image):
    """[(kind, score, box)] of the layout model. The formulas and the text blocks of a page are asked for one after the other: calculate only once"""
    key = hashlib.blake2b(image.tobytes(), digest_size=16).digest()
    with finding:
        if key not in found:
            found[key] = [(b["label"], float(b["score"]), [float(v) for v in b["coordinate"]]) for b in layout.predict(image, layout_nms=True)[0]["boxes"]]
            while len(found) > REMEMBERED_MAX:
                found.popitem(last=False)
            if "--layout-gpu" in sys.argv[3:]:
                import paddle
                paddle.device.cuda.empty_cache()                # the other models need the memory of the graphics card more
        return found[key]


def layout_of(image):
    return blocks_from([(kind, box) for kind, _, box in layout_boxes(image)])


def latex_of(answer):
    """Answer of GLM-OCR -> LaTeX without the dollar signs around it; several formulas become lines"""
    return " \\\\ ".join(p for p in (p.strip().strip("$").strip() for p in re.split(r"\$\$|(?<!\\)\\[\[\]]", answer)) if p)


def formula_lines(crop):
    """Lines of a calculation with several lines: [(top, bottom)] in the image, separated where it is white over the whole width; [] if there is only one"""
    gray = crop.min(2)
    ink = (gray < np.median(gray) - 60).astype(np.uint8)
    characters = sorted(int(h) for h, area in cv2.connectedComponentsWithStats(ink)[2][1:, 3:5] if area >= 12 and h >= 5)
    rows = np.flatnonzero(ink.sum(1) > 1)
    if not characters or not len(rows):
        return []
    size = characters[len(characters) // 2]
    lines = []
    for part in np.split(rows, np.flatnonzero(np.diff(rows) > max(6, 0.6 * size)) + 1):
        top, bottom = int(part[0]), int(part[-1]) + 1
        columns = np.flatnonzero(ink[top:bottom].sum(0))
        scrap = bottom - top < 0.9 * size or columns[-1] - columns[0] < 0.12 * ink.shape[1]        # limit of a sum, index: belongs to its neighbour
        if lines and (scrap or lines[-1][2]):
            lines[-1] = lines[-1][0], bottom, scrap and lines[-1][2]
        else:
            lines.append((top, bottom, scrap))
    edge = max(2, int(0.3 * size))
    return [(max(0, top - edge), min(len(ink), bottom + edge)) for top, bottom, _ in lines] if len(lines) > 1 else []


def read_formula(crop):
    f = min(FORMULA_SCALE, (FORMULA_PIXELS / (crop.shape[0] * crop.shape[1])) ** 0.5)
    return latex_of(transcriber.read([cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC) if f > 1 else crop], "Formula Recognition:")[0])


regions = ThreadPoolExecutor(SLOTS)


def formulas_of(image):
    """Formula regions of the page and their content as LaTeX (like formulas in paddle_reader.py)"""
    def region(part):
        kind, score, box = part
        x0, y0, x1, y1 = (max(0, int(round(v))) for v in box)
        if kind != "formula" or score < FORMULA_MIN or x1 - x0 < 4 or y1 - y0 < 4:
            return []
        # The answer for a long calculation would be cut off (Transcriber.read then returns nothing): line by line. Everything else in one piece, because white
        # gaps are not only between lines, also between a sum and its limits (development pages: 262 instead of 315 wrong characters)
        crop = image[y0:y1, x0:x1]
        lines = formula_lines(crop) if crop.shape[0] * crop.shape[1] > FORMULA_WHOLE else []
        latex = "" if lines else read_formula(crop)
        lines = lines or ([] if latex else formula_lines(crop))
        return [[read_formula(crop[top:bottom]), score, [float(x0), float(y0 + top), float(x1), float(y0 + bottom)]] for top, bottom in lines] or [
            [latex, score, [float(x0), float(y0), float(x1), float(y1)]]]
    return [f for r in regions.map(region, layout_boxes(image)) for f in r]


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
    for g in vulkan_devices(FOLDER):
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
send({"ready": True, "server": transcriber.proc.pid if transcriber.proc is not None else None})

remembered, latest_id, reported = collections.OrderedDict(), 0, False              # id -> (image, blocks)


def noted(result):
    """… with a note, once, that the graphics unit has failed and the processor continues"""
    global reported
    if transcriber.fell_back and not reported:
        result["fell_back"] = reported = True
    return result


def work(request):
    global latest_id
    if "rest" in request:                                       # another model needs the memory
        transcriber.rest()
        return {}
    if "certain" in request:                                    # how sure is GLM-OCR of the first words of this block? (is this a script it can read?)
        image, (x0, y0, x1, y1) = remembered[request["certain"]][0], [max(0, round(v)) for v in request["box"]]
        return lambda: dict(zip(("text", "certain", "tokens"), transcriber.certain(image[y0:y1, x0:x1])))
    if "read" in request:
        nr, boxes = request["read"], [[round(v) for v in b] for b in request.get("boxes") or []]
        image, blocks = remembered[nr] if request.get("more") else remembered.pop(nr)
        wanted = [b for b in blocks if b[1] in boxes] + [["text", b] for b in boxes if b not in [k[1] for k in blocks]]        # (also places outside the layout)
        return (lambda: noted({"blocks": transcriber.transcribe(image, wanted, sure=bool(request.get("sure")))})) if boxes else {"blocks": []}
    with open(request.get("formulas") or request["layout"], "rb") as f:                # (cv2.imread fails on Windows with paths that contain umlauts)
        image = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)
    blocks = layout_of(image)                                   # (here, because PaddlePaddle can only calculate one page after the other; remembered in found)
    if "formulas" in request:
        return lambda: noted({"formulas": formulas_of(image)})
    latest_id += 1
    remembered[latest_id] = image, blocks
    while len(remembered) > REMEMBERED_MAX:
        remembered.popitem(last=False)
    return {"id": latest_id, "blocks": blocks}


serve(work)
transcriber.close()
