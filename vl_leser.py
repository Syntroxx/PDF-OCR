"""Lesedienst für PaddleOCR-VL: liest eine Seite als Ganzes (Layout-Blöcke mit ihrem Text, auch Handschrift und Formeln).
Läuft in einer eigenen Python-Umgebung mit PaddlePaddle für die Grafikkarte und paddleocr[doc-parser] (folienmodus.vl_python)
und bleibt für alle Seiten eines Laufs geöffnet – das Laden des Modells dauert über eine Minute. Protokoll wie
paddle_leser.py, je Zeile ein JSON-Objekt:
  Anfrage  {"bild": "C:/…/seite.png"}
  Antwort  {"bloecke": [[Art, [x0, y0, x1, y1], Text], …]}  (Pixel; Text in Markdown, Formeln in LaTeX zwischen $,
           Tabellen in HTML) oder {"fehler": "…"}
Vor der ersten Anfrage meldet der Dienst {"bereit": true}. Ausgaben der Bibliotheken gehen nach stderr.
Mit --probe (grafikkarte_einrichten.cmd): Modell laden (beim ersten Mal herunterladen), ein Probebild lesen, {"probe": Text}
melden und enden (Rückgabe 0, bei einem Fehler {"fehler": …} und 1)."""
import json
import os
import sys

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")    # eigener Kanal für Antworten
os.dup2(2, 1)                                           # alles andere (Fortschritt, Warnungen) -> stderr
sys.stdout = sys.stderr


def send(obj):
    proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proto.flush()


try:
    import cv2
    import numpy as np
    from paddleocr import PaddleOCRVL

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

for zeile in sys.stdin:
    try:
        anfrage = json.loads(zeile)
        with open(anfrage["bild"], "rb") as f:          # (Pfade mit Umlauten: cv2.imread scheitert dort unter Windows)
            bild = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)
        bloecke = []
        for res in vl.predict(bild):
            j = res.json
            r = j.get("res", j) if isinstance(j, dict) else {}
            for b in r.get("parsing_res_list", []):
                bloecke.append([b.get("block_label") or "", [float(v) for v in b.get("block_bbox") or (0, 0, 0, 0)],
                                b.get("block_content") or ""])
        send({"bloecke": bloecke})
    except Exception as e:                              # noqa: BLE001
        send({"fehler": f"{type(e).__name__}: {e}"[:500]})
