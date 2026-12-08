"""Lesedienst für den Folienmodus: läuft in einer eigenen Python-Umgebung mit paddlepaddle + paddleocr (nicht im
Programm selbst) und bleibt für alle Seiten eines Laufs geöffnet – das Laden der Modelle dauert länger als eine
Seite. Protokoll über stdin/stdout, je Zeile ein JSON-Objekt:
  Anfrage  {"bild": "C:/…/seite.png"}
  Antwort  {"zeilen": [[Text, Wert, [x0, y0, x1, y1], [[Teilwort, [x0, y0, x1, y1]], …], [[x, y] × 4]], …]}  (Pixel;
           zuletzt das Viereck der Zeile – bei schrägen Zeilen viel enger als die achsenparallele Box)
           oder {"fehler": "…"}
  Anfrage  {"formeln": "C:/…/seite.png"}   (Formelerkennung; deren Modelle lädt erst die erste solche Anfrage)
  Antwort  {"formeln": [[LaTeX, Wert des Formelbereichs, [x0, y0, x1, y1]], …]}  (Pixel) oder {"fehler": "…"}
Vor der ersten Anfrage meldet der Dienst {"bereit": true}. Ausgaben der Bibliotheken gehen nach stderr.
Aufruf mit "nativ": ohne oneDNN (viel langsamer, nur als Rückfall, siehe folienmodus.PaddleDienst).
Aufruf mit "gpu" (in der Umgebung paddle_gpu, siehe folienmodus.FormelDienstGPU): nur Formeln, auf der Grafikkarte –
dieselben Modelle und Schritte; der Dienst lädt sie dann gleich beim Start und liest keine Zeilen."""
import json
import os
import sys

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")    # eigener Kanal für Antworten
os.dup2(2, 1)                                           # alles andere (Fortschritt, Warnungen) -> stderr
sys.stdout = sys.stderr


DET_BOX_THRESH = 0.5        # Mindestwert einer erkannten Textzeile (PaddleOCR: 0,6)
LAYOUT_MODELL = "PP-DocLayout_plus-L"      # findet Formelbereiche auf der Seite
FORMEL_MODELL = "PP-FormulaNet_plus-L"     # liest sie als LaTeX (auch Handschrift; -M liest Ziffern und Hochzahlen öfter falsch)
FORMEL_MIN = 0.5            # Mindestwert eines Formelbereichs der Layout-Erkennung
GPU = "gpu" in sys.argv[1:]
GERAET = dict(device="gpu:0") if GPU else {}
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

    if "nativ" not in sys.argv[1:] and not GPU:
        create_predictor = paddle_inference.create_predictor

        def ohne_platzierung(config):
            config.delete_pass("onednn_placement_pass")
            return create_predictor(config)
        paddle_inference.create_predictor = ohne_platzierung
    from paddleocr import PaddleOCR
    # text_det_box_thresh 0,5 statt 0,6: Auf schief oder gebogen fotografierten Buchseiten erreichen lange Zeilen die 0,6 nicht und
    # fehlten ganz (Lehrbuchseite: 59 -> 70 Zeilen, 621 sicher gelesene Zeichen mehr); tiefer (0,4) entstehen aus gebogenen Stellen
    # Kästen über mehrere Zeilen mit Unsinn.
    ocr = None if GPU else PaddleOCR(
        lang="de", use_doc_orientation_classify=False, use_doc_unwarping=False, use_textline_orientation=False,
        enable_mkldnn="nativ" not in sys.argv[1:], mkldnn_cache_capacity=1, text_det_box_thresh=DET_BOX_THRESH)
    if GPU:
        import paddle
        if not paddle.device.is_compiled_with_cuda() or paddle.device.cuda.device_count() < 1:
            raise RuntimeError("keine nutzbare NVIDIA-Grafikkarte")
        from paddleocr import FormulaRecognition, LayoutDetection
        formel_modelle = (LayoutDetection(model_name=LAYOUT_MODELL, **GERAET),
                          FormulaRecognition(model_name=FORMEL_MODELL, **GERAET))
except Exception as e:                                  # noqa: BLE001
    send({"fehler": f"PaddleOCR nicht verfügbar: {e}"})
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


for line in sys.stdin:
    if not line.strip():
        continue
    try:
        req = json.loads(line)
        if "formeln" in req:
            send({"formeln": formeln(req["formeln"])})
            continue
        # return_word_box: Wortboxen aus den Zeichenpositionen des Erkennungsmodells
        res = ocr.predict(req["bild"], return_word_box=True)[0]
        send({"zeilen": [(t, float(s), [float(v) for v in b],
                          [(w, [float(v) for v in wb]) for w, wb in zip(ws, wbs) if w.strip()],
                          [[float(x), float(y)] for x, y in poly])
                         for t, s, b, ws, wbs, poly in zip(res["rec_texts"], res["rec_scores"], res["rec_boxes"],
                                                           res["text_word"], res["text_word_boxes"], res["rec_polys"])]})
    except Exception as e:                              # noqa: BLE001
        send({"fehler": str(e)})
