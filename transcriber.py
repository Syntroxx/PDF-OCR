"""A llama-server (llama.cpp) on this computer that transcribes images of text blocks: Qwen on the graphics card for vl_reader.py, GLM-OCR
for hw_reader.py. It only listens on 127.0.0.1 with a random key and ends with the service that started it."""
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


def _end_with_us(proc):
    """Windows ends proc together with this process, even if this one crashes or is killed (job with "kill on close");
    otherwise the server would be left behind with 8 GB of graphics memory. -> handle of the job (keep it open)"""
    if os.name != "nt":
        return None
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    pointer, uint32 = ctypes.c_void_p, ctypes.c_uint32

    class Limits(ctypes.Structure):                    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("time", ctypes.c_int64 * 2), ("flags", uint32), ("working_set", ctypes.c_size_t * 2), ("active_processes", uint32),
                    ("affinity", ctypes.c_size_t), ("priority", uint32), ("scheduling", uint32), ("io", ctypes.c_uint64 * 6),
                    ("memory", ctypes.c_size_t * 4)]
    k.CreateJobObjectW.restype, k.CreateJobObjectW.argtypes = pointer, [pointer, ctypes.c_wchar_p]
    k.SetInformationJobObject.argtypes = [pointer, ctypes.c_int, pointer, uint32]
    k.AssignProcessToJobObject.argtypes = [pointer, pointer]
    job, limits = k.CreateJobObjectW(None, None), Limits()
    limits.flags = 0x2000                                    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (job and k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and k.AssignProcessToJobObject(job, int(proc._handle))):
        raise OSError(ctypes.get_last_error(), "cannot bind llama-server to this process")
    return job


def environment(*more, **single):
    """Environment for llama-server, without the variables of somebody who uses llama.cpp themselves (LLAMA_ARG_…): they would apply here too"""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("LLAMA_", "GGML_"))}
    for m in more:
        env.update(m)
    return {**env, **single}


class Transcriber:
    """llama-server with a model that reads images. It transcribes one block after the other: several at once would creep into each other's results
    (with four at a time, 6 of 140 texts differed from the run before); this way it always reads an image the same (140 of 140, measured 2026-12-23).

    task: what it should do with the image; context: tokens for image, instruction and answer; image_max: tokens per image; tile: pixels per image
    token; time_limit: seconds per block; options: more switches for llama-server; variables: environment variables for it; fallback:
    dict(options=…, variables=…, time_limit=…) to continue with as soon as something goes wrong (the processor instead of the graphics unit);
    fell_back is then True."""
    START = 180                                         # s until the server is ready (measured 5 s, longer the first time)
    RESTARTS = 3                                       # so many times per run

    def __init__(self, server, model, vision_part, *, task, context, image_max, tile, time_limit, options, fallback=None, environment=None):
        self.files, self.task, self.context, self.image_max, self.tile, self.time_limit = (server, model, vision_part), task, context, image_max, tile, time_limit
        self.options, self.environment, self.fallback, self.fell_back = options, environment or {}, fallback, False
        self.proc, self.job, self.restarts = None, None, 0
        self._start()

    def _start(self):
        self.close()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.key = secrets.token_hex(16)
        server, model, vision_part = self.files
        # --cache-ram 0, --load-mode none: otherwise it keeps every request and holds the model in main memory as well
        # (12.9 instead of 1.6 GB).
        # --offline: never use the network
        self.proc = subprocess.Popen(
            [server, "-m", model, "--mmproj", vision_part, "--host", "127.0.0.1", "--port", str(self.port), "--jinja", "--offline",
             "--no-ui", "--no-slots", "-np", "1", "-c", str(self.context),
             "--image-max-tokens", str(self.image_max), "--cache-ram", "0", "--ctx-checkpoints", "0", "--load-mode", "none", *self.options],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=environment(self.environment, LLAMA_API_KEY=self.key), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.job = _end_with_us(self.proc)

    def _fetch(self, path, data=None, time_limit=5):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data,
                                   {"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        # (without a proxy: a configured one would otherwise also get requests to this computer)
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r, timeout=time_limit)

    def wait_ready(self):
        try:
            self._wait()
        except RuntimeError:
            if self.fallback is None:
                raise
            self._fall_back()

    def _fall_back(self):
        n, self.fallback, self.fell_back = self.fallback, None, True
        self.options, self.environment, self.time_limit = n["options"], n["environment"], n["time_limit"]
        self._start()
        self._wait()

    def _wait(self):
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.START:
            if self.proc.poll() is not None:
                raise RuntimeError(f"llama-server exited during startup (code {self.proc.returncode})")
            try:
                if self._fetch("/health").status == 200:
                    return
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError("llama-server did not become ready")

    def _block(self, image, task):
        """An image of a block (BGR) -> text; "" for an answer that found no end (the model went round in circles)"""
        ok, png = cv2.imencode(".png", image)
        if not ok:
            return ""
        tokens = min(self.image_max, image.shape[0] * image.shape[1] / self.tile)
        question = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png.tobytes()).decode()}},
            {"type": "text", "text": task}]}],
            "temperature": 0, "cache_prompt": False, "chat_template_kwargs": {"enable_thinking": False},
            "max_tokens": int(min(900, 150 + 6 * tokens))}   # (none of 1190 correct answers was longer)
        a = json.load(self._fetch("/v1/chat/completions", json.dumps(question).encode(), self.time_limit))["choices"][0]
        return (a["message"].get("content") or "") if a.get("finish_reason") == "stop" else ""

    def read(self, images, task=None):
        """[image of a block (BGR)] -> [text]. If the server crashes or does not answer, it is restarted and reads the image again."""
        texts = []
        while len(texts) < len(images):
            try:
                texts.append(self._block(images[len(texts)], task or self.task))
            except urllib.error.HTTPError:              # the server is alive but cannot read this image: skip the block
                if self.fallback is not None:
                    self._fall_back()
                    continue
                texts.append("")
            except (OSError, ValueError, KeyError, IndexError):
                if self.fallback is not None:
                    self._fall_back()
                    continue
                if self.restarts >= self.RESTARTS:
                    raise RuntimeError("llama-server keeps crashing")
                self.restarts += 1
                self._start()
                self.wait_ready()
        return texts

    def transcribe(self, image, blocks, task=None):
        """[[kind, box], …] of a page (BGR) -> [[kind, box, text], …]: every block cut out on its own; task instead of the usual one (tables)"""
        h, w = image.shape[:2]
        clipped = [(kind, box, [max(0, int(box[0])), max(0, int(box[1])), min(w, int(box[2])), min(h, int(box[3]))]) for kind, box in blocks]
        clipped = [(kind, box, r) for kind, box, r in clipped if r[2] - r[0] >= 4 and r[3] - r[1] >= 4]
        texts = self.read([image[r[1]:r[3], r[0]:r[2]] for _, _, r in clipped], task)
        return [[kind, box, t] for (kind, box, _), t in zip(clipped, texts)]

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
        if self.job is not None:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self.job))
        self.proc = self.job = None
