"""Ein llama-server (llama.cpp) auf diesem Rechner, der Bilder von Textblöcken abschreibt: Qwen auf der Grafikkarte für vl_leser.py, GLM-OCR
für hs_leser.py. Er hört nur auf 127.0.0.1 mit einem zufälligen Schlüssel und endet mit dem Dienst, der ihn gestartet hat."""
import base64
import ctypes
import json
import os
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.request

import cv2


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
        raise OSError(ctypes.get_last_error(), "cannot bind llama-server to this process")
    return job


def umgebung(*mehr, **einzeln):
    """Umgebung für llama-server, ohne die Variablen von jemandem, der llama.cpp selbst benutzt (LLAMA_ARG_…): Sie gälten sonst auch hier"""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("LLAMA_", "GGML_"))}
    for m in mehr:
        env.update(m)
    return {**env, **einzeln}


class Schreiber:
    """llama-server mit einem Modell, das Bilder liest. Er schreibt einen Block nach dem anderen ab: Mehrere zugleich rechneten sich gegenseitig in
    die Ergebnisse (bei vieren 6 von 140 Texten anders als im Lauf davor); so liest er jedes Bild immer gleich (140 von 140, gemessen 2026-12-23).

    auftrag: was er mit dem Bild tun soll; kontext: Token für Bild, Anweisung und Antwort; bild_max: Token je Bild; kachel: Pixel je Bildtoken;
    frist: Sekunden je Block; optionen: weitere Schalter für llama-server; umgebung: Umgebungsvariablen für ihn; notfalls: dict(optionen=…, umgebung=…,
    frist=…), womit er weiterliest, sobald etwas schiefgeht (der Prozessor statt der Grafikeinheit) – ausgewichen ist dann True."""
    START = 180                                         # s bis der Server bereit ist (gemessen 5 s, beim ersten Mal länger)
    NEUSTARTS = 3                                       # so oft je Lauf

    def __init__(self, server, modell, bildteil, *, auftrag, kontext, bild_max, kachel, frist, optionen, notfalls=None, umgebung=None):
        self.dateien, self.auftrag, self.kontext, self.bild_max, self.kachel, self.frist = (server, modell, bildteil), auftrag, kontext, bild_max, kachel, frist
        self.optionen, self.umgebung, self.notfalls, self.ausgewichen = optionen, umgebung or {}, notfalls, False
        self.proc, self.job, self.neustarts = None, None, 0
        self._starte()

    def _starte(self):
        self.ende()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.schluessel = secrets.token_hex(16)
        server, modell, bildteil = self.dateien
        # --cache-ram 0, --load-mode none: sonst hebt er jede Anfrage auf und hält das Modell zusätzlich im Arbeitsspeicher
        # (12,9 statt 1,6 GB).
        # --offline: nie ins Netz
        self.proc = subprocess.Popen(
            [server, "-m", modell, "--mmproj", bildteil, "--host", "127.0.0.1", "--port", str(self.port), "--jinja", "--offline",
             "--no-ui", "--no-slots", "-np", "1", "-c", str(self.kontext),
             "--image-max-tokens", str(self.bild_max), "--cache-ram", "0", "--ctx-checkpoints", "0", "--load-mode", "none", *self.optionen],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=umgebung(self.umgebung, LLAMA_API_KEY=self.schluessel), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.job = _mit_uns_beenden(self.proc)

    def _hole(self, weg, daten=None, frist=5):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{weg}", daten,
                                   {"Content-Type": "application/json", "Authorization": f"Bearer {self.schluessel}"})
        # (ohne Proxy: Ein eingestellter Proxy bekäme sonst auch Anfragen an diesen Rechner)
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r, timeout=frist)

    def warte(self):
        try:
            self._warte()
        except RuntimeError:
            if self.notfalls is None:
                raise
            self._ausweichen()

    def _ausweichen(self):
        n, self.notfalls, self.ausgewichen = self.notfalls, None, True
        self.optionen, self.umgebung, self.frist = n["optionen"], n["umgebung"], n["frist"]
        self._starte()
        self._warte()

    def _warte(self):
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.START:
            if self.proc.poll() is not None:
                raise RuntimeError(f"llama-server exited during startup (code {self.proc.returncode})")
            try:
                if self._hole("/health").status == 200:
                    return
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError("llama-server did not become ready")

    def _block(self, bild, auftrag):
        """Ein Blockbild (BGR) -> Text; "" für eine Antwort, die kein Ende fand (das Modell lief im Kreis)"""
        ok, png = cv2.imencode(".png", bild)
        if not ok:
            return ""
        flaeche = min(self.bild_max, bild.shape[0] * bild.shape[1] / self.kachel)
        frage = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png.tobytes()).decode()}},
            {"type": "text", "text": auftrag}]}],
            "temperature": 0, "cache_prompt": False, "chat_template_kwargs": {"enable_thinking": False},
            "max_tokens": int(min(900, 150 + 6 * flaeche))}   # (keine von 1190 richtigen Antworten war länger)
        a = json.load(self._hole("/v1/chat/completions", json.dumps(frage).encode(), self.frist))["choices"][0]
        return (a["message"].get("content") or "") if a.get("finish_reason") == "stop" else ""

    def lies(self, bilder, auftrag=None):
        """[Blockbild (BGR)] -> [Text]. Stürzt der Server ab oder antwortet er nicht, startet er neu und liest das Bild noch einmal."""
        texte = []
        while len(texte) < len(bilder):
            try:
                texte.append(self._block(bilder[len(texte)], auftrag or self.auftrag))
            except urllib.error.HTTPError:              # der Server lebt, kann aber dieses Bild nicht lesen: Block überspringen
                if self.notfalls is not None:
                    self._ausweichen()
                    continue
                texte.append("")
            except (OSError, ValueError, KeyError, IndexError):
                if self.notfalls is not None:
                    self._ausweichen()
                    continue
                if self.neustarts >= self.NEUSTARTS:
                    raise RuntimeError("llama-server keeps crashing")
                self.neustarts += 1
                self._starte()
                self.warte()
        return texte

    def schreibe(self, bild, bloecke, auftrag=None):
        """[[Art, Box], …] einer Seite (BGR) -> [[Art, Box, Text], …]: jeden Block für sich ausgeschnitten; auftrag statt des üblichen (Tabellen)"""
        h, w = bild.shape[:2]
        ganz = [(art, box, [max(0, int(box[0])), max(0, int(box[1])), min(w, int(box[2])), min(h, int(box[3]))]) for art, box in bloecke]
        ganz = [(art, box, r) for art, box, r in ganz if r[2] - r[0] >= 4 and r[3] - r[1] >= 4]
        texte = self.lies([bild[r[1]:r[3], r[0]:r[2]] for _, _, r in ganz], auftrag)
        return [[art, box, t] for (art, box, _), t in zip(ganz, texte)]

    def ende(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
        if self.job is not None:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self.job))
        self.proc = self.job = None
