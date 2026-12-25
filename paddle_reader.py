"""Reader service for accuracy "Best": runs in its own Python environment with paddlepaddle + paddleocr (not in the program itself) and
stays open for all pages of a run, because loading the models takes longer than a page. Protocol via stdin/stdout, one JSON object per line:
  Request  {"image": "C:/…/page.png"}
  Answer   {"lines": [[text, score, [x0, y0, x1, y1], [[part, [x0, y0, x1, y1]], …], [[x, y] × 4]], …]}  (pixels;
           last the quadrilateral of the line, much tighter than the axis-parallel box if the line is slanted)
           or {"error": "…"}
  Request  {"formulas": "C:/…/page.png"}   (formula recognition; its models are only loaded by the first such request)
  Answer   {"formulas": [[LaTeX, score of the formula region, [x0, y0, x1, y1]], …]}  (pixels) or {"error": "…"}
  Request  {"find_lines": "C:/…/page.png"}   (only the first step: find the lines, read nothing)
  Answer   {"polys": [[[x, y] × 4], …]}  (the quadrilaterals as the detection model returns them, whole pixels) or {"error": "…"}
Before the first request, the service reports {"ready": true}. Output of the libraries goes to stderr.
Called with "native": without oneDNN (much slower, only as a fallback, see readers.PaddleService).
Called with "gpu" (in the environment paddle_gpu, see readers.FormulaServiceGPU): only formulas, on the graphics card,
with the same models and steps; the service then loads them right at the start and reads no lines.
Called with "gpu-lines" (likewise, see readers.LineServiceGPU): reads on the graphics card the lines that the service on the processor
has found: request {"image": "C:/…/page.png", "polys": <answer to find_lines>}, answer as above; the same models, calculated without
TF32 and therefore like the processor."""
import json
import os
import sys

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
    # Without TF32 (tensor cores with a shortened mantissa) the graphics card calculates like the processor: on 39 page images
    # 30052/30052 words were the same and scores within 0.0005 (with TF32: 12 words and 36 lines differed). Finding the lines still
    # placed 2 of 4116 lines differently by 1 px, and that changed the reading for the worse in two places (round 2026-12-16), so
    # the processor keeps finding them and here they are only read. Has to be set before CUDA.
    os.environ["NVIDIA_TF32_OVERRIDE"] = "0"
DEVICE = dict(device="gpu:0") if GPU or GPU_LINES else {}
formula_models = None


def send(obj):
    proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proto.flush()


try:
    # oneDNN: the same results in a sixth of the time (measured on 44 pages: text and boxes the same, scores within
    # 0.00003; a slide 28 -> 4.5 s). The placement pass ("onednn_placement_pass") is turned off: it moves all operations to
    # oneDNN and fails on Windows with Paddle 3.3 ("ConvertPirAttribute2RuntimeAttribute"); the expensive convolutions get
    # there through the other passes anyway. mkldnn_cache_capacity=1: the cache would hold calculation buffers for every page
    # format (peak 6.0 instead of 3.7 GB) and saves no time here.
    import paddle.inference as paddle_inference

    if "native" not in sys.argv[1:] and not GPU and not GPU_LINES:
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
    if GPU_LINES:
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


def _inner():
    return ocr.paddlex_pipeline._pipeline            # the OCR pipeline of PaddleX (one device)


def find_lines(path):
    """Only the first step of PaddleOCR, finding the lines, exactly as in ocr.predict (the same way of loading the image, the same
    settings); nothing is read. -> the quadrilaterals of the detection model (before sorting) as lists."""
    inner = _inner()
    det, rec = inner.text_det_model, inner.text_rec_model
    found = []

    def find(*a, **k):
        r = list(det(*a, **k))
        found.append(r[0]["dt_polys"])
        return r

    def read_nothing(images, **k):                    # score below every threshold: no line is taken over
        for _ in images:
            yield {"rec_text": "", "rec_score": -1.0, "vis_font": None}
    inner.text_det_model, inner.text_rec_model = find, read_nothing
    try:
        ocr.predict(path, return_word_box=False)
    finally:
        inner.text_det_model, inner.text_rec_model = det, rec
    return found[0].tolist()


def read_lines(path, polys):
    """Read the lines that the processor has found (find_lines): ocr.predict, except that the detection returns the given
    quadrilaterals; sorting, cutting out, reading and word boxes work as usual."""
    import numpy as np
    inner = _inner()
    det = inner.text_det_model
    given = np.array(polys, dtype=np.int16)           # this is how the model returns them (even if empty: shape (0,))

    def return_given(images, **k):
        return [{"dt_polys": given} for _ in images]
    inner.text_det_model = return_given
    try:
        return ocr.predict(path, return_word_box=True)[0]
    finally:
        inner.text_det_model = det


for line in sys.stdin:
    if not line.strip():
        continue
    try:
        req = json.loads(line)
        if "formulas" in req:
            send({"formulas": formulas(req["formulas"])})
            continue
        if "find_lines" in req:
            send({"polys": find_lines(req["find_lines"])})
            continue
        if GPU_LINES and "polys" not in req:
            raise ValueError("this service needs detected lines (polys)")
        # return_word_box: word boxes from the character positions of the recognition model
        res = read_lines(req["image"], req["polys"]) if "polys" in req else ocr.predict(req["image"], return_word_box=True)[0]
        send({"lines": [(t, float(s), [float(v) for v in b],
                          [(w, [float(v) for v in wb]) for w, wb in zip(ws, wbs) if w.strip()],
                          [[float(x), float(y)] for x, y in poly])
                         for t, s, b, ws, wbs, poly in zip(res["rec_texts"], res["rec_scores"], res["rec_boxes"],
                                                           res["text_word"], res["text_word_boxes"], res["rec_polys"])]})
    except Exception as e:                              # noqa: BLE001
        send({"error": str(e)})
