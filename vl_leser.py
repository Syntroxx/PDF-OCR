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
Eine Anfrage "lesen" mit "weiter": true merkt sich n weiter: Danach können andere Blöcke derselben Seite folgen. Mit "tabelle": true sind die Blöcke
Tabellen: Qwen schreibt je Tabellenzeile eine Zeile, die Zellen durch | getrennt.
Mit --qwen SERVER MODELL BILDTEIL liest Qwen3.5-9B die Blöcke (llama-server von llama.cpp mit zwei GGUF-Dateien) statt
PaddleOCR-VL: Handschrift liest es besser (Entwicklungsseiten 2026-12-23: 931 statt 866 von 1017 Wörtern) und mehr als doppelt so
schnell. Von PaddleOCR-VL bleibt nur das Layoutmodell, das große Modell wird nicht geladen. Der Server läuft auf diesem Rechner,
hört nur auf 127.0.0.1 mit einem zufälligen Schlüssel und endet mit diesem Dienst.
Mit --probe (teile.py): Modell laden (beim ersten Mal herunterladen), ein Probebild lesen, {"probe": Text}
melden und enden (Rückgabe 0, bei einem Fehler {"fehler": …} und 1)."""
import collections
import copy
import json
import os
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))     # für schreiber.py (-I lässt den Ordner des Skripts weg)

proto = os.fdopen(os.dup(1), "w", encoding="utf-8")    # eigener Kanal für Antworten
os.dup2(2, 1)                                           # alles andere (Fortschritt, Warnungen) -> stderr
sys.stdout = sys.stderr
# PaddlePaddle findet seine Modelle nicht, wenn im Pfad Umlaute stehen (C:\Users\Jürgen\…) – wohl aber ab dem Arbeitsordner
modelle = os.environ.get("PADDLE_PDX_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".paddlex")
if not modelle.isascii() and os.path.isdir(modelle):
    os.chdir(modelle)
    os.environ["PADDLE_PDX_CACHE_HOME"] = "."


def send(obj):
    proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proto.flush()


ZUSTAND = {"modus": None, "layout": None, "boxen": ()}  # Schritt der laufenden Anfrage (Anfragen kommen nacheinander)
GEMERKT_MAX = 32                                        # so viele Seiten zwischen Layout und Lesen (Seiten laufen parallel)


def _gleich(a, b):
    return all(abs(float(x) - float(y)) <= 0.5 for x, y in zip(a, b))


# Qwen3.5-9B: 1024 Token je Bild (32 x 32 Pixel je Token), 99 % der Blöcke haben unter 500; ohne diese Grenze belegt der Server 11,7 statt 7,9 GB
# Grafikspeicher. -t 2: Auf der Grafikkarte helfen mehr Kerne nicht, sie warten nur (286 statt 119 s Rechenzeit). -fa off: Mit Flash Attention stürzt
# llama.cpp mit CUDA unter Windows bei Modellen wie diesem ab ("illegal memory access", Meldung 34157, ausprobiert 2026-12-23: nach 191 Blöcken)
QWEN = dict(auftrag="Schreibe den Text in diesem Bild (Handschrift oder Druck, meist Deutsch) genau so ab, wie er dasteht. Behalte die "
                    "Zeilenumbrüche des Bilds. Nichts übersetzen, verbessern, erklären oder ergänzen. Formeln in LaTeX zwischen "
                    "$-Zeichen. Gib nur die Abschrift aus.",
            kontext=2048, bild_max=1024, kachel=1024, frist=120, optionen=["-t", "2", "-fa", "off"])
QWEN_TABELLE = ("Schreibe den Inhalt dieser Tabelle (Handschrift oder Druck, meist Deutsch) genau so ab, wie er dasteht: jede Tabellenzeile in eine Zeile, "
                "die Zellen durch | getrennt. Leere Zellen bleiben leer. Nichts übersetzen, verbessern, erklären oder ergänzen. Gib nur die Abschrift aus.")
qwen = None
if "--qwen" in sys.argv[1:]:
    try:                                                # gleich starten: Er lädt, während PaddlePaddle startet
        from schreiber import Schreiber
        qwen = Schreiber(*sys.argv[sys.argv.index("--qwen") + 1:][:3], **QWEN)
    except Exception as e:                              # noqa: BLE001
        send({"fehler": f"Qwen: {e}"})
        sys.exit(1)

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
    class _KeinModell:
        """Statt des großen Modells, wenn Qwen liest: Für das Layout wird es nie gefragt, nur seine Stapelgröße"""
        batch_sampler = type("Stapel", (), {"batch_size": 1})()

        def predict(self, *a, **k):
            raise RuntimeError("PaddleOCR-VL is not loaded")

        def close(self):
            pass

    _modell_laden = _pipeline._PaddleOCRVLPipeline.create_model

    def _nur_layout(self, config, **k):
        if qwen is not None and isinstance(config, dict) and config.get("module_name") == "vl_recognition":
            return _KeinModell()
        return _modell_laden(self, config, **k)
    _pipeline._PaddleOCRVLPipeline.create_model = _nur_layout
    _pipeline._PaddleOCRVLPipeline.__init__ = _init_mit_layout
    _pipeline._PaddleOCRVLPipeline._paddleocr_vl_collect_page_vlm_entries_core = _sammeln_auswahl

    vl = PaddleOCRVL()
    if qwen is not None:
        qwen.warte()
except Exception as e:                                  # noqa: BLE001
    send({"fehler": f"{'Qwen' if qwen is not None else 'PaddleOCR-VL'}: {e}"})
    if qwen is not None:
        qwen.ende()
    sys.exit(1)
def bloecke_von(bild):
    bloecke = []
    for res in vl.predict(bild):
        j = res.json
        r = j.get("res", j) if isinstance(j, dict) else {}
        for b in r.get("parsing_res_list", []):
            bloecke.append([b.get("block_label") or "", [float(v) for v in b.get("block_bbox") or (0, 0, 0, 0)],
                            b.get("block_content") or ""])
    return bloecke


def layout_von(bild):
    """-> (Blöcke ohne Text, Layout für das spätere Lesen mit PaddleOCR-VL)"""
    ZUSTAND.update(modus="layout", layout=None)
    try:
        return [b[:2] for b in bloecke_von(bild)], ZUSTAND["layout"]
    finally:
        ZUSTAND.update(modus=None, layout=None)


if "--probe" in sys.argv[1:]:
    try:
        probe = np.full((160, 900, 3), 255, np.uint8)
        cv2.putText(probe, "Probe 123", (30, 110), cv2.FONT_HERSHEY_SIMPLEX, 3, (0, 0, 0), 6, cv2.LINE_AA)
        if qwen is not None:
            layout_von(probe)                           # (lädt das Layoutmodell beim ersten Mal herunter)
            gelesen = qwen.lies([probe])
        else:
            gelesen = [t for _, _, t in bloecke_von(probe)]
        send({"probe": " ".join(gelesen)})
    except Exception as e:                              # noqa: BLE001
        send({"fehler": f"{type(e).__name__}: {e}"[:500]})
        sys.exit(1)
    finally:
        if qwen is not None:
            qwen.ende()
    sys.exit(0)
send({"bereit": True, "server": qwen.proc.pid} if qwen is not None else {"bereit": True})


gemerkt = collections.OrderedDict()                     # id -> (Bild, Blöcke, Layout) zwischen den beiden Schritten
naechste = 0
for zeile in sys.stdin:
    try:
        anfrage = json.loads(zeile)
        if "lesen" in anfrage:
            nr = anfrage["lesen"]
            bild, alle, layout = gemerkt[nr] if anfrage.get("weiter") else gemerkt.pop(nr)
            boxen, bloecke = anfrage.get("boxen") or [], []
            if boxen and qwen is not None:
                bloecke = qwen.schreibe(bild, [b for b in alle if any(_gleich(b[1], x) for x in boxen)], QWEN_TABELLE if anfrage.get("tabelle") else None)
            elif boxen:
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
            send({"bloecke": qwen.schreibe(bild, layout_von(bild)[0]) if qwen is not None else bloecke_von(bild)})
            continue
        bloecke, layout = layout_von(bild)
        naechste += 1
        gemerkt[naechste] = (bild, bloecke, layout)
        while len(gemerkt) > GEMERKT_MAX:
            gemerkt.popitem(last=False)
        send({"id": naechste, "bloecke": bloecke})
    except Exception as e:                              # noqa: BLE001
        send({"fehler": f"{type(e).__name__}: {e}"[:500]})
if qwen is not None:
    qwen.ende()
