"""A llama-server (llama.cpp) on this computer that transcribes images of text blocks: Qwen on the graphics card for vl_reader.py, GLM-OCR
for hw_reader.py; or whole pages: Kurrent Transcriber for readers.OldScriptService. It only listens on 127.0.0.1 with a random key and ends with the
process that started it."""
import base64
import ctypes
import json
import math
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


# Vulkan is in a folder of its own and is only loaded if the graphics unit is to read: this way a faulty driver does not disturb the processor. The path
# is relative to llama-server.exe (llama.cpp does not read it as UTF-8). Without COOPMAT2, an NVIDIA extension: with it, the 12th or 84th of 190 blocks
# failed, without it none (b13655)
VULKAN = {"GGML_BACKEND_PATH": "vulkan\\ggml-vulkan.dll", "GGML_VK_DISABLE_COOPMAT2": "1"}


def vulkan_devices(folder):
    """Graphics units that the llama.cpp in this folder can calculate on: ["Vulkan0", …]"""
    try:
        r = subprocess.run([os.path.join(folder, "llama-server.exe"), "--list-devices"], env=environment(VULKAN), capture_output=True, text=True, errors="replace",
                           timeout=60, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return [z.split(":")[0].strip() for z in r.stdout.splitlines() if z.strip().startswith("Vulkan") and ":" in z]
    except (OSError, subprocess.SubprocessError):
        return []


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

    def _ask(self, image, task, max_tokens, **more):
        """Question about an image (BGR), with or without a task in words -> answer ("message", "finish_reason", …), {} if the image cannot be encoded"""
        ok, png = cv2.imencode(".png", image)
        if not ok:
            return {}
        question = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png.tobytes()).decode()}},
            *([{"type": "text", "text": task}] if task else [])]}],
            "temperature": 0, "cache_prompt": False, "chat_template_kwargs": {"enable_thinking": False}, "max_tokens": max_tokens, **more}
        return json.load(self._fetch("/v1/chat/completions", json.dumps(question).encode(), self.time_limit))["choices"][0]

    def _block(self, image, task, sure=False):
        """An image of a block (BGR) -> text; "" for an answer that found no end (the model went round in circles). sure: -> (text, how sure the model is of it)"""
        tokens = min(self.image_max, image.shape[0] * image.shape[1] / self.tile)
        a = self._ask(image, task, int(min(900, 150 + 6 * tokens)), **(self.PROBABILITIES if sure else {}))      # (none of 1190 correct answers was longer)
        text = (a["message"].get("content") or "") if a.get("finish_reason") == "stop" else ""
        return (text, self._sureness(a)[0]) if sure else text

    def _reliably(self, action, otherwise):
        """action(). If the server crashes or does not answer, it is restarted and tries again; otherwise: result if it is alive but cannot do it"""
        while True:
            try:
                return action()
            except urllib.error.HTTPError:              # the server is alive but cannot read this image
                if self.fallback is None:
                    return otherwise
                self._fall_back()
            except (OSError, ValueError, KeyError, IndexError):
                if self.fallback is not None:
                    self._fall_back()
                    continue
                if self.restarts >= self.RESTARTS:
                    raise RuntimeError("llama-server keeps crashing")
                self.restarts += 1
                self._start()
                self.wait_ready()

    def read(self, images, task=None, sure=False):
        """[image of a block (BGR)] -> [text], with sure [(text, how sure the model is of it)]"""
        return [self._reliably(lambda image=image: self._block(image, task or self.task, sure), ("", 0.0) if sure else "") for image in images]

    PROBABILITIES = dict(logprobs=True, top_logprobs=1)

    @staticmethod
    def _sureness(answer):
        """(mean probability of the tokens of an answer from 0 to 1, their number)"""
        p = [t["logprob"] for t in ((answer.get("logprobs") or {}).get("content") or [])]
        return (math.exp(sum(p) / len(p)) if p else 0.0), len(p)

    def certain(self, image, max_tokens=64, **more):
        """Read an image (BGR) and say how sure the model is -> (text, mean probability of its tokens from 0 to 1, number of tokens, finished?)"""
        def action():
            a = self._ask(image, self.task, max_tokens, **self.PROBABILITIES, **more)
            return (a.get("message") or {}).get("content") or "", *self._sureness(a), a.get("finish_reason") == "stop"
        return self._reliably(action, ("", 0.0, 0, False))

    def transcribe(self, image, blocks, task=None, sure=False):
        """[[kind, box], …] of a page (BGR) -> [[kind, box, text], …]: every block cut out on its own; task instead of the usual one (tables).
        sure: -> [[kind, box, text, how sure the model is of it], …]"""
        h, w = image.shape[:2]
        clipped = [(kind, box, [max(0, int(box[0])), max(0, int(box[1])), min(w, int(box[2])), min(h, int(box[3]))]) for kind, box in blocks]
        clipped = [(kind, box, r) for kind, box, r in clipped if r[2] - r[0] >= 4 and r[3] - r[1] >= 4]
        texts = self.read([image[r[1]:r[3], r[0]:r[2]] for _, _, r in clipped], task, sure)
        return [[kind, box, *(t if sure else (t,))] for (kind, box, _), t in zip(clipped, texts)]

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
        if self.job is not None:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self.job))
        self.proc = self.job = None
