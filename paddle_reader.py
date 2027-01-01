"""Reader service for accuracy "Best": runs in its own Python environment with paddlepaddle + paddleocr (not in the program itself) and
stays open for all pages of a run, because loading the models takes longer than a page. Protocol via stdin/stdout, one JSON object per line:
  Request  {"image": "C:/…/page.png"}
  Answer   {"lines": [[text, score, [x0, y0, x1, y1], [[part, [x0, y0, x1, y1]], …], [[x, y] × 4]], …]}  (pixels;
           last the quadrilateral of the line, much tighter than the axis-parallel box if the line is slanted)
           or {"error": "…"}
  Request  {"formulas": "C:/…/page.png"}   (formula recognition; its models are only loaded by the first such request)
  Answer   {"formulas": [[LaTeX, score of the formula region, [x0, y0, x1, y1]], …]}  (pixels) or {"error": "…"}
Before the first request, the service reports {"ready": true}. Output of the libraries goes to stderr.
Called with "native": without oneDNN (much slower, only as a fallback, see readers.PaddleService).
Called with "--onnx FOLDER DEVICE": the same models in the format of ONNX Runtime (modules.py), DEVICE "dml": on the graphics unit through DirectML, whether
from AMD, Intel or NVIDIA (1.0 instead of 8.3 s per page on an RTX 4060 Ti), "cpu": on the processor (5.6 s). 895 of 901 lines are the same as with PaddlePaddle.
Called with "gpu" (in the environment paddle_gpu, see readers.FormulaServiceGPU): only formulas, on the graphics card,
with the same models and steps; the service then loads them right at the start and reads no lines.
Called with "gpu-lines" (likewise, see readers.LineServiceGPU): finds and reads the lines on the graphics card, requests and answers as above; the same
models, calculated without TF32 and therefore almost like the processor."""
import json
import os
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))     # for transcriber.py (-I leaves out the folder of the script)

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")    # own channel for answers
os.dup2(2, 1)                                           # everything else (progress, warnings) -> stderr
sys.stdout = sys.stderr
# PaddlePaddle does not find its models if the path contains umlauts (C:\Users\Jürgen\…), but it does relative to the working folder
models = os.environ.get("PADDLE_PDX_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".paddlex")
if not models.isascii() and os.path.isdir(models):
    os.chdir(models)
    os.environ["PADDLE_PDX_CACHE_HOME"] = "."


DET_BOX_THRESH = 0.5        # minimum score of a detected line of text (PaddleOCR: 0.6)
LAYOUT_MODEL = "PP-DocLayout_plus-L"      # finds the formula regions of the page
FORMULA_MODEL = "PP-FormulaNet_plus-L"     # reads them as LaTeX (handwriting too; -M gets digits and exponents wrong more often)
FORMULA_MIN = 0.5            # minimum score of a formula region from the layout detection
GPU = "gpu" in sys.argv[1:]
GPU_LINES = "gpu-lines" in sys.argv[1:]
# the models that lang="de" chooses on the processor (these are bundled in paddle\modelle)
LINE_MODELS = dict(text_detection_model_name="PP-OCRv6_medium_det", text_recognition_model_name="PP-OCRv6_medium_rec")
if GPU_LINES:
    # Without TF32 (tensor cores with a shortened mantissa) the graphics card calculates like the processor: the text of given lines was the same on 39 page
    # images (with TF32: 12 words and 36 lines differed). Single lines are found with an edge 1 px off, which changes the text of about one line in 300, for the
    # better as often as for the worse; finding them takes 0.2 s here and 3 to 10 s on the processor. Has to be set before CUDA.
    os.environ["NVIDIA_TF32_OVERRIDE"] = "0"
DEVICE = dict(device="gpu:0") if GPU or GPU_LINES else {}
ONNX = sys.argv[sys.argv.index("--onnx") + 1:][:2] if "--onnx" in sys.argv[1:] else None
formula_models = None
loading = True


def send(obj):
    proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proto.flush()


try:
    # oneDNN: the same results in a sixth of the time (measured on 44 pages: text and boxes the same, scores within
    # 0.00003; a slide 28 -> 4.5 s). The placement pass ("onednn_placement_pass") is turned off: it moves all operations to
    # oneDNN and fails on Windows with Paddle 3.3 ("ConvertPirAttribute2RuntimeAttribute"); the expensive convolutions get
    # there through the other passes anyway. mkldnn_cache_capacity=1: the cache would hold calculation buffers for every page
    # format (peak 6.0 instead of 3.7 GB) and saves no time here.
    if ONNX:
        sys.path.insert(0, ONNX[0])                    # onnxruntime lies next to its models
        from transcriber import give_back, onnx_engine
        LINE_MODELS.update(text_detection_model_dir=os.path.join(ONNX[0], LINE_MODELS["text_detection_model_name"]),
                           text_recognition_model_dir=os.path.join(ONNX[0], LINE_MODELS["text_recognition_model_name"]), **onnx_engine(ONNX[1]))
    elif "native" not in sys.argv[1:] and not GPU and not GPU_LINES:
        import paddle.inference as paddle_inference
        create_predictor = paddle_inference.create_predictor

        def without_placement(config):
            config.delete_pass("onednn_placement_pass")
            return create_predictor(config)
        paddle_inference.create_predictor = without_placement
    from paddleocr import PaddleOCR
    # text_det_box_thresh 0.5 instead of 0.6: on book pages photographed at an angle or with a curve, long lines do not reach 0.6 and
    # were missing completely (textbook page: 59 -> 70 lines, 621 more characters read with confidence); lower (0.4), curved parts
    # turn into boxes across several lines with nonsense.
    if GPU or GPU_LINES:
        import paddle
        if not paddle.device.is_compiled_with_cuda() or paddle.device.cuda.device_count() < 1:
            raise RuntimeError("no usable NVIDIA graphics card")
    if GPU_LINES or ONNX:
        ocr = PaddleOCR(lang="de", use_doc_orientation_classify=False, use_doc_unwarping=False,
                        use_textline_orientation=False, text_det_box_thresh=DET_BOX_THRESH, **LINE_MODELS, **DEVICE)
    else:
        ocr = None if GPU else PaddleOCR(
            lang="de", use_doc_orientation_classify=False, use_doc_unwarping=False, use_textline_orientation=False,
            enable_mkldnn="native" not in sys.argv[1:], mkldnn_cache_capacity=1, text_det_box_thresh=DET_BOX_THRESH)
    if GPU:
        from paddleocr import FormulaRecognition, LayoutDetection
        formula_models = (LayoutDetection(model_name=LAYOUT_MODEL, **DEVICE),
                          FormulaRecognition(model_name=FORMULA_MODEL, **DEVICE))
except Exception as e:                                  # noqa: BLE001
    send({"error": f"PaddleOCR: {e}"})
    sys.exit(1)
send({"ready": True})


def formulas(path):
    """Formula regions of the page and their content as LaTeX."""
    global formula_models
    import cv2
    import numpy as np
    if formula_models is None:
        from paddleocr import FormulaRecognition, LayoutDetection
        formula_models = (LayoutDetection(model_name=LAYOUT_MODEL, **DEVICE),
                          FormulaRecognition(model_name=FORMULA_MODEL, **DEVICE))
    lay, rec = formula_models
    with open(path, "rb") as f:                        # (paths with umlauts: cv2.imread fails there on Windows)
        image = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)
    out = []
    for b in lay.predict(image)[0]["boxes"]:
        if b["label"] != "formula" or b["score"] < FORMULA_MIN:
            continue
        x0, y0, x1, y1 = (int(round(v)) for v in b["coordinate"])
        x0, y0 = max(0, x0), max(0, y0)
        if x1 - x0 < 4 or y1 - y0 < 4:
            continue
        latex = rec.predict(image[y0:y1, x0:x1])[0]["rec_formula"]
        out.append((latex, float(b["score"]), [float(x0), float(y0), float(x1), float(y1)]))
    return out


def lines(image, parts=None, longest=None):
    """Lines of the page image (path): [(text, score, [x0, y0, x1, y1], [(word, box), …], corners), …]. To save memory (readers.SEARCH_AREA), it looks for them in
    parts: [[top, bottom, from, to], …], rows of the image and which lines count; or in a smaller image with longest pixels on the longer side."""
    size = dict(text_det_limit_side_len=longest, text_det_limit_type="max") if longest else {}
    if parts:
        import cv2
        import numpy as np
        with open(image, "rb") as f:                   # (paths with umlauts: cv2.imread fails there on Windows)
            page = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)
    out = []
    for top, bottom, first, last in parts or [(0, 0, 0, float("inf"))]:
        # return_word_box: word boxes from the character positions of the recognition model
        res = ocr.predict(page[top:bottom].copy() if parts else image, return_word_box=True, **size)[0]

        def box(b):
            return [float(b[0]), float(b[1]) + top, float(b[2]), float(b[3]) + top]
        out += [(t, float(s), box(b), [(w, box(wb)) for w, wb in zip(ws, wbs) if w.strip()], [[float(x), float(y) + top] for x, y in poly])
                for t, s, b, ws, wbs, poly in zip(res["rec_texts"], res["rec_scores"], res["rec_boxes"],
                                                  res["text_word"], res["text_word_boxes"], res["rec_polys"])
                if first <= (float(b[1]) + float(b[3])) / 2 + top < last]
    return out


def release():
    """Give the graphics memory that PaddlePaddle keeps for the next page back: the other models need it more, and taking it again costs no time. With DirectML
    the main memory, once the first page has loaded the rest"""
    global loading
    if GPU or GPU_LINES:
        import paddle
        paddle.device.cuda.empty_cache()
    elif ONNX and ONNX[1] == "dml" and loading:
        loading = False
        give_back()


for line in sys.stdin:
    if not line.strip():
        continue
    try:
        req = json.loads(line)
        if "formulas" in req:
            send({"formulas": formulas(req["formulas"])})
            release()
            continue
        send({"lines": lines(**req)})
        release()
    except Exception as e:                              # noqa: BLE001
        send({"error": str(e)})
