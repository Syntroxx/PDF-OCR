"""Lesedienst für den Folienmodus: läuft in einer eigenen Python-Umgebung mit paddlepaddle + paddleocr (nicht im
Programm selbst) und bleibt für alle Seiten eines Laufs geöffnet – das Laden der Modelle dauert länger als eine
Seite. Protokoll über stdin/stdout, je Zeile ein JSON-Objekt:
  Anfrage  {"bild": "C:/…/seite.png"}
  Antwort  {"zeilen": [[Text, Wert, [x0, y0, x1, y1], [[Teilwort, [x0, y0, x1, y1]], …], [[x, y] × 4]], …]}  (Pixel;
           zuletzt das Viereck der Zeile – bei schrägen Zeilen viel enger als die achsenparallele Box)
           oder {"fehler": "…"}
  Anfrage  {"formeln": "C:/…/seite.png"}   (Formelerkennung; deren Modelle lädt erst die erste solche Anfrage)
  Antwort  {"formeln": [[LaTeX, Wert des Formelbereichs, [x0, y0, x1, y1]], …]}  (Pixel) oder {"fehler": "…"}
  Anfrage  {"zeilen_finden": "C:/…/seite.png"}   (nur der erste Schritt: die Zeilen finden, nichts lesen)
  Antwort  {"polys": [[[x, y] × 4], …]}  (die Vierecke, wie sie das Erkennungsmodell liefert, ganze Pixel) oder {"fehler": "…"}
Vor der ersten Anfrage meldet der Dienst {"bereit": true}. Ausgaben der Bibliotheken gehen nach stderr.
Aufruf mit "nativ": ohne oneDNN (viel langsamer, nur als Rückfall, siehe folienmodus.PaddleDienst).
Aufruf mit "gpu" (in der Umgebung paddle_gpu, siehe folienmodus.FormelDienstGPU): nur Formeln, auf der Grafikkarte –
dieselben Modelle und Schritte; der Dienst lädt sie dann gleich beim Start und liest keine Zeilen.
Aufruf mit "gpu-zeilen" (ebenso, siehe folienmodus.ZeilenDienstGPU): liest auf der Grafikkarte die Zeilen, die der Dienst
auf dem Prozessor gefunden hat – Anfrage {"bild": "C:/…/seite.png", "polys": <Antwort von zeilen_finden>}, Antwort wie
oben; dieselben Modelle, ohne TF32 gerechnet und damit wie der Prozessor."""
import json
import os
import sys

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")    # eigener Kanal für Antworten
os.dup2(2, 1)                                           # alles andere (Fortschritt, Warnungen) -> stderr
sys.stdout = sys.stderr
# PaddlePaddle findet seine Modelle nicht, wenn im Pfad Umlaute stehen (C:\Users\Jürgen\…) – wohl aber ab dem Arbeitsordner
modelle = os.environ.get("PADDLE_PDX_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".paddlex")
if not modelle.isascii() and os.path.isdir(modelle):
    os.chdir(modelle)
    os.environ["PADDLE_PDX_CACHE_HOME"] = "."


DET_BOX_THRESH = 0.5        # Mindestwert einer erkannten Textzeile (PaddleOCR: 0,6)
LAYOUT_MODELL = "PP-DocLayout_plus-L"      # findet Formelbereiche auf der Seite
FORMEL_MODELL = "PP-FormulaNet_plus-L"     # liest sie als LaTeX (auch Handschrift; -M liest Ziffern und Hochzahlen öfter falsch)
FORMEL_MIN = 0.5            # Mindestwert eines Formelbereichs der Layout-Erkennung
GPU = "gpu" in sys.argv[1:]
GPU_ZEILEN = "gpu-zeilen" in sys.argv[1:]
# die Modelle, die lang="de" auf dem Prozessor wählt (so liegen sie in paddle\modelle bei)
ZEILEN_MODELLE = dict(text_detection_model_name="PP-OCRv6_medium_det", text_recognition_model_name="PP-OCRv6_medium_rec")
if GPU_ZEILEN:
    # Ohne TF32 (Tensorkerne mit gekürzter Mantisse) rechnet die Grafikkarte wie der Prozessor: an 39 Seitenbildern
    # 30052/30052 Wörter gleich, Werte auf 0,0005 (mit TF32: 12 Wörter und 36 Zeilen anders). Das Finden der Zeilen
    # grenzte trotzdem 2 von 4116 Zeilen um 1 px anders ab, und das änderte die Lesung an zwei Stellen zum Schlechteren
    # (Runde 2026-12-16) – darum findet sie weiter der Prozessor, hier wird nur gelesen. Muss vor CUDA gesetzt sein.
    os.environ["NVIDIA_TF32_OVERRIDE"] = "0"
GERAET = dict(device="gpu:0") if GPU or GPU_ZEILEN else {}
formel_modelle = None


def send(obj):
    proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proto.flush()


try:
    # oneDNN: dieselben Ergebnisse in einem Sechstel der Zeit (gemessen an 44 Seiten: Text und Boxen gleich, Werte auf
    # 0,00003 genau; Folie 28 -> 4,5 s). Die Platzierungs-Stufe ("onednn_placement_pass") ist abgeschaltet: Sie verlegt
    # alle Operationen nach oneDNN und bricht unter Windows mit Paddle 3.3 ab ("ConvertPirAttribute2RuntimeAttribute");
    # die teuren Faltungen kommen schon über die übrigen Stufen dorthin. mkldnn_cache_capacity=1: Der Zwischenspeicher
    # hielte je Seitenformat Rechenpuffer fest (Spitze 6,0 statt 3,7 GB) und bringt hier keine Zeit.
    import paddle.inference as paddle_inference

    if "nativ" not in sys.argv[1:] and not GPU and not GPU_ZEILEN:
        create_predictor = paddle_inference.create_predictor

        def ohne_platzierung(config):
            config.delete_pass("onednn_placement_pass")
            return create_predictor(config)
        paddle_inference.create_predictor = ohne_platzierung
    from paddleocr import PaddleOCR
    # text_det_box_thresh 0,5 statt 0,6: Auf schief oder gebogen fotografierten Buchseiten erreichen lange Zeilen die 0,6 nicht und
    # fehlten ganz (Lehrbuchseite: 59 -> 70 Zeilen, 621 sicher gelesene Zeichen mehr); tiefer (0,4) entstehen aus gebogenen Stellen
    # Kästen über mehrere Zeilen mit Unsinn.
    if GPU or GPU_ZEILEN:
        import paddle
        if not paddle.device.is_compiled_with_cuda() or paddle.device.cuda.device_count() < 1:
            raise RuntimeError("no usable NVIDIA graphics card")
    if GPU_ZEILEN:
        ocr = PaddleOCR(lang="de", use_doc_orientation_classify=False, use_doc_unwarping=False,
                        use_textline_orientation=False, text_det_box_thresh=DET_BOX_THRESH, **ZEILEN_MODELLE, **GERAET)
    else:
        ocr = None if GPU else PaddleOCR(
            lang="de", use_doc_orientation_classify=False, use_doc_unwarping=False, use_textline_orientation=False,
            enable_mkldnn="nativ" not in sys.argv[1:], mkldnn_cache_capacity=1, text_det_box_thresh=DET_BOX_THRESH)
    if GPU:
        from paddleocr import FormulaRecognition, LayoutDetection
        formel_modelle = (LayoutDetection(model_name=LAYOUT_MODELL, **GERAET),
                          FormulaRecognition(model_name=FORMEL_MODELL, **GERAET))
except Exception as e:                                  # noqa: BLE001
    send({"fehler": f"PaddleOCR: {e}"})
    sys.exit(1)
send({"bereit": True})


def formeln(pfad):
    """Formelbereiche der Seite und ihr Inhalt als LaTeX."""
    global formel_modelle
    import cv2
    import numpy as np
    if formel_modelle is None:
        from paddleocr import FormulaRecognition, LayoutDetection
        formel_modelle = (LayoutDetection(model_name=LAYOUT_MODELL, **GERAET),
                          FormulaRecognition(model_name=FORMEL_MODELL, **GERAET))
    lay, rec = formel_modelle
    with open(pfad, "rb") as f:                        # (Pfade mit Umlauten: cv2.imread scheitert dort unter Windows)
        bild = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)
    out = []
    for b in lay.predict(bild)[0]["boxes"]:
        if b["label"] != "formula" or b["score"] < FORMEL_MIN:
            continue
        x0, y0, x1, y1 = (int(round(v)) for v in b["coordinate"])
        x0, y0 = max(0, x0), max(0, y0)
        if x1 - x0 < 4 or y1 - y0 < 4:
            continue
        latex = rec.predict(bild[y0:y1, x0:x1])[0]["rec_formula"]
        out.append((latex, float(b["score"]), [float(x0), float(y0), float(x1), float(y1)]))
    return out


def _innen():
    return ocr.paddlex_pipeline._pipeline            # die OCR-Pipeline von PaddleX (ein Gerät)


def zeilen_finden(pfad):
    """Nur der erste Schritt von PaddleOCR – die Zeilen finden –, genau wie in ocr.predict (dieselbe Einlesung, dieselben
    Einstellungen); gelesen wird nichts. -> die Vierecke des Erkennungsmodells (vor dem Sortieren) als Listen."""
    innen = _innen()
    det, rec = innen.text_det_model, innen.text_rec_model
    gefunden = []

    def finden(*a, **k):
        r = list(det(*a, **k))
        gefunden.append(r[0]["dt_polys"])
        return r

    def nicht_lesen(bilder, **k):                    # Wert unter jeder Schwelle: keine Zeile wird übernommen
        for _ in bilder:
            yield {"rec_text": "", "rec_score": -1.0, "vis_font": None}
    innen.text_det_model, innen.text_rec_model = finden, nicht_lesen
    try:
        ocr.predict(pfad, return_word_box=False)
    finally:
        innen.text_det_model, innen.text_rec_model = det, rec
    return gefunden[0].tolist()


def zeilen_lesen(pfad, polys):
    """Die Zeilen lesen, die der Prozessor gefunden hat (zeilen_finden): ocr.predict, nur dass das Finden die
    vorgegebenen Vierecke liefert – Sortieren, Ausschneiden, Lesen und Wortboxen laufen wie sonst."""
    import numpy as np
    innen = _innen()
    det = innen.text_det_model
    vorgabe = np.array(polys, dtype=np.int16)           # so liefert sie das Modell (auch leer: Form (0,))

    def vorgegeben(bilder, **k):
        return [{"dt_polys": vorgabe} for _ in bilder]
    innen.text_det_model = vorgegeben
    try:
        return ocr.predict(pfad, return_word_box=True)[0]
    finally:
        innen.text_det_model = det


for line in sys.stdin:
    if not line.strip():
        continue
    try:
        req = json.loads(line)
        if "formeln" in req:
            send({"formeln": formeln(req["formeln"])})
            continue
        if "zeilen_finden" in req:
            send({"polys": zeilen_finden(req["zeilen_finden"])})
            continue
        if GPU_ZEILEN and "polys" not in req:
            raise ValueError("this service needs detected lines (polys)")
        # return_word_box: Wortboxen aus den Zeichenpositionen des Erkennungsmodells
        res = zeilen_lesen(req["bild"], req["polys"]) if "polys" in req else ocr.predict(req["bild"], return_word_box=True)[0]
        send({"zeilen": [(t, float(s), [float(v) for v in b],
                          [(w, [float(v) for v in wb]) for w, wb in zip(ws, wbs) if w.strip()],
                          [[float(x), float(y)] for x, y in poly])
                         for t, s, b, ws, wbs, poly in zip(res["rec_texts"], res["rec_scores"], res["rec_boxes"],
                                                           res["text_word"], res["text_word_boxes"], res["rec_polys"])]})
    except Exception as e:                              # noqa: BLE001
        send({"fehler": str(e)})
