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
Eine Anfrage "lesen" mit "weiter": true merkt sich n weiter: Danach können andere Blöcke derselben Seite folgen.
Mit --qwen SERVER MODELL BILDTEIL liest Qwen3.5-9B die Blöcke (llama-server von llama.cpp mit zwei GGUF-Dateien) statt
PaddleOCR-VL: Handschrift liest es besser (Entwicklungsseiten 2026-12-23: 931 statt 866 von 1017 Wörtern) und mehr als doppelt so
schnell. Von PaddleOCR-VL bleibt nur das Layoutmodell, das große Modell wird nicht geladen. Der Server läuft auf diesem Rechner,
hört nur auf 127.0.0.1 mit einem zufälligen Schlüssel und endet mit diesem Dienst.
Mit --probe (grafikkarte_einrichten.cmd): Modell laden (beim ersten Mal herunterladen), ein Probebild lesen, {"probe": Text}
melden und enden (Rückgabe 0, bei einem Fehler {"fehler": …} und 1)."""
import base64
import collections
import copy
import ctypes
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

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


def _mit_uns_beenden(proc):
    """Windows beendet proc zusammen mit diesem Prozess, auch wenn der abstürzt oder beendet wird (Job mit "kill on close") –
    sonst bliebe der Server mit 8 GB Grafikspeicher übrig. -> Handle des Jobs (offen lassen)"""
    if os.name != "nt":
        return None
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    zeiger, zahl = ctypes.c_void_p, ctypes.c_uint32

    class Grenzen(ctypes.Structure):                    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("zeit", ctypes.c_int64 * 2), ("flags", zahl), ("satz", ctypes.c_size_t * 2), ("aktiv", zahl),
                    ("kerne", ctypes.c_size_t), ("vorrang", zahl), ("klasse", zahl), ("ein_aus", ctypes.c_uint64 * 6),
                    ("speicher", ctypes.c_size_t * 4)]
    k.CreateJobObjectW.restype, k.CreateJobObjectW.argtypes = zeiger, [zeiger, ctypes.c_wchar_p]
    k.SetInformationJobObject.argtypes = [zeiger, ctypes.c_int, zeiger, zahl]
    k.AssignProcessToJobObject.argtypes = [zeiger, zeiger]
    job, g = k.CreateJobObjectW(None, None), Grenzen()
    g.flags = 0x2000                                    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (job and k.SetInformationJobObject(job, 9, ctypes.byref(g), ctypes.sizeof(g))
            and k.AssignProcessToJobObject(job, int(proc._handle))):
        raise OSError(ctypes.get_last_error(), "llama-server lässt sich nicht an diesen Prozess binden")
    return job


class Qwen:
    """Qwen3.5-9B in llama.cpp: ein llama-server auf der Grafikkarte, der einzelne Blockbilder abschreibt. Er liest einen nach dem
    anderen: Vier zugleich wären 1,6-mal so schnell, rechneten sich aber gegenseitig in die Ergebnisse (6 von 140 Texten anders als
    im Lauf davor); so liest er jedes Bild immer gleich (140 von 140, gemessen 2026-12-23)."""
    KONTEXT = 2048                                      # Token: Bild, Anweisung und Antwort
    BILD_MAX = 1024                                     # Token je Bild (32 x 32 Pixel je Token); 99 % der Blöcke haben unter 500.
                                                        # Ohne diese Grenze belegt der Server 11,7 statt 7,9 GB Grafikspeicher
    START = 180                                         # s bis der Server bereit ist (gemessen 5 s, beim ersten Mal länger)
    ZEIT = 120                                          # s je Block
    NEUSTARTS = 3                                       # so oft je Lauf
    AUFTRAG = ("Schreibe den Text in diesem Bild (Handschrift oder Druck, meist Deutsch) genau so ab, wie er dasteht. Behalte die "
               "Zeilenumbrüche des Bilds. Nichts übersetzen, verbessern, erklären oder ergänzen. Formeln in LaTeX zwischen "
               "$-Zeichen. Gib nur die Abschrift aus.")

    def __init__(self, server, modell, bildteil):
        self.dateien, self.proc, self.job, self.neustarts = (server, modell, bildteil), None, None, 0
        self._starte()

    def _starte(self):
        self.ende()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.schluessel = secrets.token_hex(16)
        server, modell, bildteil = self.dateien
        # Wer llama.cpp selbst benutzt, hat vielleicht dessen Variablen gesetzt (LLAMA_ARG_…): Sie gälten sonst auch hier
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("LLAMA_", "GGML_"))}
        env["LLAMA_API_KEY"] = self.schluessel
        # --cache-ram 0, --load-mode none: sonst hebt er jede Anfrage auf und hält das Modell zusätzlich im Arbeitsspeicher
        # (12,9 statt 1,6 GB). -t 2: Auf der Grafikkarte helfen mehr Kerne nicht, sie warten nur (286 statt 119 s Rechenzeit)
        # -fa off: Mit Flash Attention stürzt llama.cpp unter Windows mit Modellen wie diesem ab ("illegal memory access",
        # Meldung 34157, ausprobiert 2026-12-23: nach 191 Blöcken). --offline: nie ins Netz
        self.proc = subprocess.Popen(
            [server, "-m", modell, "--mmproj", bildteil, "--host", "127.0.0.1", "--port", str(self.port), "--jinja", "--offline",
             "--no-ui", "--no-slots", "-np", "1", "-c", str(self.KONTEXT), "-t", "2", "-fa", "off",
             "--image-max-tokens", str(self.BILD_MAX), "--cache-ram", "0", "--ctx-checkpoints", "0", "--load-mode", "none"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.job = _mit_uns_beenden(self.proc)

    def _hole(self, weg, daten=None, frist=5):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{weg}", daten,
                                   {"Content-Type": "application/json", "Authorization": f"Bearer {self.schluessel}"})
        # (ohne Proxy: Ein eingestellter Proxy bekäme sonst auch Anfragen an diesen Rechner)
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r, timeout=frist)

    def warte(self):
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.START:
            if self.proc.poll() is not None:
                raise RuntimeError(f"llama-server endete beim Start (Rückgabe {self.proc.returncode})")
            try:
                if self._hole("/health").status == 200:
                    return
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError("llama-server wird nicht bereit")

    def _block(self, bild):
        """Ein Blockbild (BGR) -> Text; "" für eine Antwort, die kein Ende fand (das Modell lief im Kreis)"""
        ok, png = cv2.imencode(".png", bild)
        if not ok:
            return ""
        flaeche = min(self.BILD_MAX, bild.shape[0] * bild.shape[1] / 1024)
        frage = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png.tobytes()).decode()}},
            {"type": "text", "text": self.AUFTRAG}]}],
            "temperature": 0, "cache_prompt": False, "chat_template_kwargs": {"enable_thinking": False},
            "max_tokens": int(min(900, 150 + 6 * flaeche))}   # (keine von 1190 richtigen Antworten war länger)
        a = json.load(self._hole("/v1/chat/completions", json.dumps(frage).encode(), self.ZEIT))["choices"][0]
        return (a["message"].get("content") or "") if a.get("finish_reason") == "stop" else ""

    def lies(self, bilder):
        """[Blockbild (BGR)] -> [Text]. Stürzt der Server ab oder antwortet er nicht, startet er neu und liest das Bild noch einmal."""
        texte = []
        while len(texte) < len(bilder):
            try:
                texte.append(self._block(bilder[len(texte)]))
            except urllib.error.HTTPError:              # der Server lebt, kann aber dieses Bild nicht lesen: Block überspringen
                texte.append("")
            except (OSError, ValueError, KeyError, IndexError):
                if self.neustarts >= self.NEUSTARTS:
                    raise RuntimeError("llama-server stürzt wiederholt ab")
                self.neustarts += 1
                self._starte()
                self.warte()
        return texte

    def ende(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
        if self.job is not None:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self.job))
        self.proc = self.job = None


qwen = None
if "--qwen" in sys.argv[1:]:
    try:                                                # gleich starten: Er lädt, während PaddlePaddle startet
        qwen = Qwen(*sys.argv[sys.argv.index("--qwen") + 1:][:3])
    except Exception as e:                              # noqa: BLE001
        send({"fehler": f"Qwen nicht verfügbar: {e}"})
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
            raise RuntimeError("PaddleOCR-VL ist nicht geladen")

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
    send({"fehler": f"{'Qwen' if qwen is not None else 'PaddleOCR-VL'} nicht verfügbar: {e}"})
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


def qwen_lesen(bild, bloecke):
    """[[Art, Box], …] -> [[Art, Box, Text], …]: jeden Block für sich ausgeschnitten"""
    h, w = bild.shape[:2]
    ganz = [(art, box, [max(0, int(box[0])), max(0, int(box[1])), min(w, int(box[2])), min(h, int(box[3]))]) for art, box in bloecke]
    ganz = [(art, box, r) for art, box, r in ganz if r[2] - r[0] >= 4 and r[3] - r[1] >= 4]
    texte = qwen.lies([bild[r[1]:r[3], r[0]:r[2]] for _, _, r in ganz])
    return [[art, box, t] for (art, box, _), t in zip(ganz, texte)]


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
                bloecke = qwen_lesen(bild, [b for b in alle if any(_gleich(b[1], x) for x in boxen)])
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
            send({"bloecke": qwen_lesen(bild, layout_von(bild)[0]) if qwen is not None else bloecke_von(bild)})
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
