"""Lesedienst für PaddleOCR-VL: liest eine Seite als Ganzes (Layout-Blöcke mit ihrem Text, auch Handschrift und Formeln).
Läuft in einer eigenen Python-Umgebung mit PaddlePaddle für die Grafikkarte und paddleocr[doc-parser] (folienmodus.vl_python)
und bleibt für alle Seiten eines Laufs geöffnet – das Laden des Modells dauert über eine Minute. Protokoll wie
paddle_leser.py, je Zeile ein JSON-Objekt:
  Anfrage  {"bild": "C:/…/seite.png"}
  Antwort  {"bloecke": [[Art, [x0, y0, x1, y1], Text], …]}  (Pixel; Text in Markdown, Formeln in LaTeX zwischen $,
           Tabellen in HTML) oder {"fehler": "…"}
In zwei Schritten (das Programm braucht nur die Blöcke, die es ersetzen könnte – auf gedruckten Seiten kaum einen):
  Anfrage  {"layout": "C:/…/seite.png"}
  Antwort  {"id": n, "bloecke": [[Art, [x0, y0, x1, y1]], …]} – nur das Layout; Bild und Layout bleiben unter n gemerkt
  Anfrage  {"lesen": n, "boxen": [[x0, y0, x1, y1], …]}
  Antwort  {"bloecke": [[Art, [x0, y0, x1, y1], Text], …]} – nur diese Blöcke, mit dem gemerkten Layout gelesen (nicht neu
           bestimmt); danach ist n vergessen, auch bei leerer Liste. Das Modell liest jeden Block für sich (Stapelgröße 1):
           Ein Block liest sich so genau wie in der ganzen Seite.
Vor der ersten Anfrage meldet der Dienst {"bereit": true}. Ausgaben der Bibliotheken gehen nach stderr.
Mit --probe (grafikkarte_einrichten.cmd): Modell laden (beim ersten Mal herunterladen), ein Probebild lesen, {"probe": Text}
melden und enden (Rückgabe 0, bei einem Fehler {"fehler": …} und 1)."""
import collections
import copy
import json
import os
import sys

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")    # eigener Kanal für Antworten
os.dup2(2, 1)                                           # alles andere (Fortschritt, Warnungen) -> stderr
sys.stdout = sys.stderr


def send(obj):
    proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proto.flush()


ZUSTAND = {"modus": None, "layout": None, "boxen": ()}  # Schritt der laufenden Anfrage (Anfragen kommen nacheinander)
GEMERKT_MAX = 32                                        # so viele Seiten zwischen Layout und Lesen (Seiten laufen parallel)


def _gleich(a, b):
    return all(abs(float(x) - float(y)) <= 0.5 for x, y in zip(a, b))


try:
    import cv2
    import numpy as np
    from paddleocr import PaddleOCRVL
    from paddlex.inference.pipelines.paddleocr_vl import pipeline as _pipeline

    class _Layout:
        """Das Layoutmodell der Pipeline: Beim Layout-Schritt wird sein Ergebnis gemerkt, beim Lesen kommt es wieder –
        so liest der zweite Schritt genau die Blöcke des ersten."""

        def __init__(self, modell):
            self.__dict__["_modell"] = modell

        def __getattr__(self, name):
            return getattr(self._modell, name)

        def __setattr__(self, name, wert):
            setattr(self._modell, name, wert)

        def __call__(self, *a, **k):
            if ZUSTAND["modus"] == "lesen" and ZUSTAND["layout"] is not None:
                return copy.deepcopy(ZUSTAND["layout"])
            r = list(self._modell(*a, **k))
            if ZUSTAND["modus"] == "layout":
                ZUSTAND["layout"] = copy.deepcopy(r)
            return r

    _init = _pipeline._PaddleOCRVLPipeline.__init__
    _sammeln = _pipeline._PaddleOCRVLPipeline._paddleocr_vl_collect_page_vlm_entries_core

    def _init_mit_layout(self, *a, **k):
        _init(self, *a, **k)
        if getattr(self, "layout_det_model", None) is not None:
            self.layout_det_model = _Layout(self.layout_det_model)

    def _sammeln_auswahl(self, page_idx, blocks_for_img, imgs_in_doc_for_img, layout_prep_cfg):
        """Die Blöcke, die das Modell liest: beim Layout-Schritt keiner, beim Lesen nur die gewünschten"""
        eintraege, spotting, weg = _sammeln(self, page_idx, blocks_for_img, imgs_in_doc_for_img, layout_prep_cfg)
        if ZUSTAND["modus"] == "layout":
            eintraege = []
        elif ZUSTAND["modus"] == "lesen":
            eintraege = [e for e in eintraege if any(_gleich(blocks_for_img[e[1]]["box"], b) for b in ZUSTAND["boxen"])]
        return eintraege, spotting, weg
    _pipeline._PaddleOCRVLPipeline.__init__ = _init_mit_layout
    _pipeline._PaddleOCRVLPipeline._paddleocr_vl_collect_page_vlm_entries_core = _sammeln_auswahl

    vl = PaddleOCRVL()
except Exception as e:                                  # noqa: BLE001
    send({"fehler": f"PaddleOCR-VL nicht verfügbar: {e}"})
    sys.exit(1)
if "--probe" in sys.argv[1:]:
    try:
        probe = np.full((160, 900, 3), 255, np.uint8)
        cv2.putText(probe, "Probe 123", (30, 110), cv2.FONT_HERSHEY_SIMPLEX, 3, (0, 0, 0), 6, cv2.LINE_AA)
        gelesen = []
        for res in vl.predict(probe):
            j = res.json
            r = j.get("res", j) if isinstance(j, dict) else {}
            gelesen += [b.get("block_content") or "" for b in r.get("parsing_res_list", [])]
        send({"probe": " ".join(gelesen)})
    except Exception as e:                              # noqa: BLE001
        send({"fehler": f"{type(e).__name__}: {e}"[:500]})
        sys.exit(1)
    sys.exit(0)
send({"bereit": True})


def bloecke_von(bild):
    bloecke = []
    for res in vl.predict(bild):
        j = res.json
        r = j.get("res", j) if isinstance(j, dict) else {}
        for b in r.get("parsing_res_list", []):
            bloecke.append([b.get("block_label") or "", [float(v) for v in b.get("block_bbox") or (0, 0, 0, 0)],
                            b.get("block_content") or ""])
    return bloecke


gemerkt = collections.OrderedDict()                     # id -> (Bild, Layout) zwischen den beiden Schritten
naechste = 0
for zeile in sys.stdin:
    try:
        anfrage = json.loads(zeile)
        if "lesen" in anfrage:
            bild, layout = gemerkt.pop(anfrage["lesen"])
            boxen, bloecke = anfrage.get("boxen") or [], []
            if boxen:
                ZUSTAND.update(modus="lesen", layout=layout, boxen=boxen)
                try:
                    bloecke = [b for b in bloecke_von(bild) if any(_gleich(b[1], x) for x in boxen)]
                finally:
                    ZUSTAND.update(modus=None, layout=None, boxen=())
            send({"bloecke": bloecke})
            continue
        with open(anfrage.get("layout") or anfrage["bild"], "rb") as f:   # (Pfade mit Umlauten: cv2.imread scheitert
            bild = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)   # dort unter Windows)
        if "layout" not in anfrage:
            send({"bloecke": bloecke_von(bild)})
            continue
        ZUSTAND.update(modus="layout", layout=None)
        try:
            bloecke = bloecke_von(bild)
            layout = ZUSTAND["layout"]
        finally:
            ZUSTAND.update(modus=None, layout=None)
        naechste += 1
        gemerkt[naechste] = (bild, layout)
        while len(gemerkt) > GEMERKT_MAX:
            gemerkt.popitem(last=False)
        send({"id": naechste, "bloecke": [b[:2] for b in bloecke]})
    except Exception as e:                              # noqa: BLE001
        send({"fehler": f"{type(e).__name__}: {e}"[:500]})
