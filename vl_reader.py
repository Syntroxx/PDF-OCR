"""Reader service for PaddleOCR-VL: reads a page as a whole (layout blocks with their text, including handwriting and formulas).
Runs in its own Python environment with PaddlePaddle for the graphics card and paddleocr[doc-parser] (readers.vl_python) and stays open for
all pages of a run, because loading the model takes over a minute. Protocol as in paddle_reader.py, one JSON object per line:
  Request  {"image": "C:/…/page.png"}
  Answer   {"blocks": [[kind, [x0, y0, x1, y1], text], …]}  (pixels; text in Markdown, formulas in LaTeX between $, tables in HTML)
           or {"error": "…"}
In two steps (the program only needs the blocks it might replace, which on printed pages is hardly any):
  Request  {"layout": "C:/…/page.png"}
  Answer   {"id": n, "blocks": [[kind, [x0, y0, x1, y1]], …]}: just the layout; image and layout are remembered under n
  Request  {"read": n, "boxes": [[x0, y0, x1, y1], …]}
  Answer   {"blocks": [[kind, [x0, y0, x1, y1], text], …]}: just these blocks, read with the remembered layout (not determined again);
           after that n is forgotten, even with an empty list. The model reads each block on its own (batch size 1):
           a block is read exactly as it is within the whole page.
Before the first request, the service reports {"ready": true}. Output of the libraries goes to stderr.
A request with "to": n gets an answer with "to": n. Qwen reads the blocks of several requests at the same time, so the answers may come in another order.
A request "read" with "more": true keeps n: other blocks of the same page may follow. With "table": true the blocks are tables:
Qwen writes one line per table row, with the cells separated by |.
With --qwen SERVER MODEL VISION_PART, Qwen3.5-9B reads the blocks (llama-server of llama.cpp with two GGUF files) instead of
PaddleOCR-VL: it reads handwriting better (development pages 2026-12-23: 931 instead of 866 of 1017 words) and more than twice as
fast. Only the layout model of PaddleOCR-VL remains, the large model is not loaded. The server runs on this computer, listens only
on 127.0.0.1 with a random key and ends with this service.
With --probe (modules.py): load the model (download it the first time), read a sample image, report {"probe": text}
and end (return code 0, or {"error": …} and 1 after an error)."""
import collections
import copy
import json
import os
import sys
import threading

sys.path.append(os.path.dirname(os.path.abspath(__file__)))     # for transcriber.py (-I leaves out the folder of the script)

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")    # own channel for answers
os.dup2(2, 1)                                           # everything else (progress, warnings) -> stderr
sys.stdout = sys.stderr
# PaddlePaddle does not find its models if the path contains umlauts (C:\Users\Jürgen\…), but it does relative to the working folder
models = os.environ.get("PADDLE_PDX_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".paddlex")
if not models.isascii() and os.path.isdir(models):
    os.chdir(models)
    os.environ["PADDLE_PDX_CACHE_HOME"] = "."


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


STATE = {"mode": None, "layout": None, "boxes": ()}  # step of the current request (requests come one after the other)
REMEMBERED_MAX = 32                                        # so many pages between layout and reading (pages run in parallel)


def _same(a, b):
    return all(abs(float(x) - float(y)) <= 0.5 for x, y in zip(a, b))


# Qwen3.5-9B: 1024 tokens per image (32 x 32 pixels per token), 99 % of the blocks need less than 500; without this limit the server takes 11.7
# instead of 7.9 GB of graphics memory. -t 2: with the graphics card more cores do not help, they only wait (286 instead of 119 s of processor time).
# -fa off: with flash attention, llama.cpp with CUDA crashes on Windows with models like this one ("illegal memory access", issue 34157, tried
# 2026-12-23: after 191 blocks). The instructions are in German because the documents are, and because that is how everything was measured.
QWEN = dict(task="Schreibe den Text in diesem Bild (Handschrift oder Druck, meist Deutsch) genau so ab, wie er dasteht. Behalte die "
                    "Zeilenumbrüche des Bilds. Nichts übersetzen, verbessern, erklären oder ergänzen. Formeln in LaTeX zwischen "
                    "$-Zeichen. Gib nur die Abschrift aus.",
            context=2048, image_max=1024, tile=1024, time_limit=300, options=["-t", "2", "-fa", "off"])
QWEN_TABLE = ("Schreibe den Inhalt dieser Tabelle (Handschrift oder Druck, meist Deutsch) genau so ab, wie er dasteht: jede Tabellenzeile in eine Zeile, "
                "die Zellen durch | getrennt. Leere Zellen bleiben leer. Nichts übersetzen, verbessern, erklären oder ergänzen. Gib nur die Abschrift aus.")
# English pages: with the German instructions it translated a printed paragraph into German once in 12 pages, although they forbid it
QWEN_ENGLISH = ("Transcribe the text in this image (handwriting or print, mostly English) exactly as it stands. Keep the line breaks of the image. Do not translate, "
                "correct, explain or add anything. Formulas in LaTeX between $ signs. Output only the transcription.")
QWEN_TABLE_ENGLISH = ("Transcribe the content of this table (handwriting or print, mostly English) exactly as it stands: every table row on a line of its own, the cells "
                      "separated by |. Empty cells stay empty. Do not translate, correct, explain or add anything. Output only the transcription.")
qwen = None
if "--qwen" in sys.argv[1:]:
    try:                                                # start right away: it loads while PaddlePaddle starts
        from transcriber import SLOTS, Transcriber
        qwen = Transcriber(*sys.argv[sys.argv.index("--qwen") + 1:][:3], slots=SLOTS, **QWEN)
    except Exception as e:                              # noqa: BLE001
        send({"error": f"Qwen: {e}"})
        sys.exit(1)

try:
    import cv2
    import numpy as np
    import paddle
    from paddleocr import PaddleOCRVL
    from paddlex.inference.pipelines.paddleocr_vl import pipeline as _pipeline

    class _Layout:
        """The layout model of the pipeline: in the layout step its result is remembered, and for reading it is returned again,
        so the second step reads exactly the blocks of the first."""

        def __init__(self, model):
            self.__dict__["_model"] = model

        def __getattr__(self, name):
            return getattr(self._model, name)

        def __setattr__(self, name, value):
            setattr(self._model, name, value)

        def __call__(self, *a, **k):
            if STATE["mode"] == "read" and STATE["layout"] is not None:
                return copy.deepcopy(STATE["layout"])
            r = list(self._model(*a, **k))
            if STATE["mode"] == "layout":
                STATE["layout"] = copy.deepcopy(r)
            return r

    _init = _pipeline._PaddleOCRVLPipeline.__init__
    _collect = _pipeline._PaddleOCRVLPipeline._paddleocr_vl_collect_page_vlm_entries_core

    def _init_with_layout(self, *a, **k):
        _init(self, *a, **k)
        if getattr(self, "layout_det_model", None) is not None:
            self.layout_det_model = _Layout(self.layout_det_model)

    def _collect_wanted(self, page_idx, blocks_for_img, imgs_in_doc_for_img, layout_prep_cfg):
        """The blocks the model reads: none in the layout step, only the wanted ones for reading"""
        entries, spotting, dropped = _collect(self, page_idx, blocks_for_img, imgs_in_doc_for_img, layout_prep_cfg)
        if STATE["mode"] == "layout":
            entries = []
        elif STATE["mode"] == "read":
            entries = [e for e in entries if any(_same(blocks_for_img[e[1]]["box"], b) for b in STATE["boxes"])]
        return entries, spotting, dropped
    class _NoModel:
        """Instead of the large model if Qwen reads: for the layout it is never asked, except for its batch size"""
        batch_sampler = type("Batch", (), {"batch_size": 1})()

        def predict(self, *a, **k):
            raise RuntimeError("PaddleOCR-VL is not loaded")

        def close(self):
            pass

    _create_model = _pipeline._PaddleOCRVLPipeline.create_model

    def _layout_only(self, config, **k):
        if qwen is not None and isinstance(config, dict) and config.get("module_name") == "vl_recognition":
            return _NoModel()
        return _create_model(self, config, **k)
    _pipeline._PaddleOCRVLPipeline.create_model = _layout_only
    _pipeline._PaddleOCRVLPipeline.__init__ = _init_with_layout
    _pipeline._PaddleOCRVLPipeline._paddleocr_vl_collect_page_vlm_entries_core = _collect_wanted

    vl = PaddleOCRVL()
    if qwen is not None:
        qwen.wait_ready()
except Exception as e:                                  # noqa: BLE001
    send({"error": f"{'Qwen' if qwen is not None else 'PaddleOCR-VL'}: {e}"})
    if qwen is not None:
        qwen.close()
    sys.exit(1)
def blocks_of(image):
    blocks = []
    # Without its queues in the layout step: there is only one page, and its threads would wait for each other for half a second (0.12 instead of 0.62 s, same blocks)
    for res in vl.predict(image, use_queues=False if STATE["mode"] == "layout" else None):
        j = res.json
        r = j.get("res", j) if isinstance(j, dict) else {}
        for b in r.get("parsing_res_list", []):
            blocks.append([b.get("block_label") or "", [float(v) for v in b.get("block_bbox") or (0, 0, 0, 0)],
                            b.get("block_content") or ""])
    return blocks


def layout_of(image):
    """-> (blocks without text, layout for reading later with PaddleOCR-VL)"""
    STATE.update(mode="layout", layout=None)
    try:
        return [b[:2] for b in blocks_of(image)], STATE["layout"]
    finally:
        STATE.update(mode=None, layout=None)
        paddle.device.cuda.empty_cache()                # Qwen and the other models need the memory of the graphics card more


if "--probe" in sys.argv[1:]:
    try:
        sample = np.full((160, 900, 3), 255, np.uint8)
        cv2.putText(sample, "Probe 123", (30, 110), cv2.FONT_HERSHEY_SIMPLEX, 3, (0, 0, 0), 6, cv2.LINE_AA)
        if qwen is not None:
            layout_of(sample)                           # (downloads the layout model the first time)
            read_text = qwen.read([sample])
        else:
            read_text = [t for _, _, t in blocks_of(sample)]
        send({"probe": " ".join(read_text)})
    except Exception as e:                              # noqa: BLE001
        send({"error": f"{type(e).__name__}: {e}"[:500]})
        sys.exit(1)
    finally:
        if qwen is not None:
            qwen.close()
    sys.exit(0)
send({"ready": True, "server": qwen.proc.pid} if qwen is not None else {"ready": True})


remembered = collections.OrderedDict()                     # id -> (image, blocks, layout) between the two steps
latest_id = 0


def work(request):
    global latest_id
    if "certain" in request:                            # how sure is Qwen of the first words of this block? (is this a script it can read?)
        image, (x0, y0, x1, y1) = remembered[request["certain"]][0], [max(0, round(v)) for v in request["box"]]
        if qwen is None:
            return {"certain": 0.0, "tokens": 0, "text": ""}
        return lambda: dict(zip(("text", "certain", "tokens"), qwen.certain(image[y0:y1, x0:x1])))
    if "read" in request:
        nr = request["read"]
        image, all_blocks, layout = remembered[nr] if request.get("more") else remembered.pop(nr)
        boxes, blocks = request.get("boxes") or [], []
        if boxes and qwen is not None:
            wanted = [b for b in all_blocks if any(_same(b[1], x) for x in boxes)] + [["text", x] for x in boxes if not any(_same(b[1], x) for b in all_blocks)]
            table, usual = (QWEN_TABLE_ENGLISH, QWEN_ENGLISH) if request.get("english") else (QWEN_TABLE, None)
            return lambda: {"blocks": qwen.transcribe(image, wanted, table if request.get("table") else usual, bool(request.get("sure")))}
        if boxes:
            STATE.update(mode="read", layout=layout, boxes=boxes)
            try:
                blocks = [b for b in blocks_of(image) if any(_same(b[1], x) for x in boxes)]
            finally:
                STATE.update(mode=None, layout=None, boxes=())
        return {"blocks": blocks}
    with open(request.get("layout") or request["image"], "rb") as f:       # (paths with umlauts: cv2.imread fails
        image = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)       # there on Windows)
    if "layout" not in request:
        return {"blocks": qwen.transcribe(image, layout_of(image)[0]) if qwen is not None else blocks_of(image)}
    blocks, layout = layout_of(image)
    latest_id += 1
    remembered[latest_id] = (image, blocks, layout)
    while len(remembered) > REMEMBERED_MAX:
        remembered.popitem(last=False)
    return {"id": latest_id, "blocks": blocks}


serve(work)
if qwen is not None:
    qwen.close()
