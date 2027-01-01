"""A llama-server (llama.cpp) on this computer that transcribes images of text blocks: Qwen on the graphics card for vl_reader.py, GLM-OCR
for hw_reader.py; or whole pages: Kurrent Transcriber for readers.OldScriptService. It only listens on 127.0.0.1 with a random key and ends with the
process that started it."""
import base64
import contextlib
import ctypes
import json
import math
import os
import secrets
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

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


SLOTS = 1 if os.environ.get("PDF_OCR_ONE_AT_A_TIME") else 4          # blocks that a graphics unit reads at the same time (six are no faster than four)


def onnx_engine(device):
    """Arguments for the models of PaddleOCR to calculate with ONNX Runtime (its folder is already in sys.path). device: "dml" (DirectML: the graphics unit, whether
    from AMD, Intel or NVIDIA) or "cpu" """
    import onnxruntime
    onnxruntime.disable_telemetry_events()              # Microsoft's packages for Windows otherwise report their use to the system, which may pass it on
    if device == "dml":                                 # (DirectML needs both of these)
        config = dict(providers=["DmlExecutionProvider", "CPUExecutionProvider"], enable_mem_pattern=False, execution_mode="sequential")
    else:
        config = dict(providers=["CPUExecutionProvider"], intra_op_num_threads=int(os.environ.get("OMP_NUM_THREADS") or os.cpu_count() or 4))
    return dict(engine="onnxruntime", engine_config=config)


def give_back(process=-1):
    """Return main memory that was only needed for loading the models to Windows (-1: of this process, otherwise a handle). What is used again comes back by
    itself: then a reader service takes 0.1 to 0.3 instead of 0.7 to 1.1 GB, llama-server 0.1 instead of 0.4 to 0.5 GB, and they are just as fast"""
    try:
        ctypes.windll.psapi.EmptyWorkingSet(ctypes.c_void_p(int(process)))
    except (OSError, AttributeError):
        pass


class Transcriber:
    """llama-server with a model that reads images, up to slots blocks at the same time. On a graphics unit four at once take little more time than one: 48
    blocks with Qwen 52 instead of 106 s, with GLM-OCR 24 instead of 32 s. They creep a little into each other's results: 47 of 48 texts are the same, 1722
    of 1724 words, for the better as often as for the worse. With one at a time (PDF_OCR_ONE_AT_A_TIME) an image is always read the same.

    task: what it should do with the image; context: tokens for image, instruction and answer; image_max: tokens per image; tile: pixels per image
    token; time_limit: seconds per block; options: more switches for llama-server; variables: environment variables for it; fallback:
    dict(options=…, variables=…, time_limit=…) to continue with as soon as something goes wrong (the processor instead of the graphics unit);
    fell_back is then True. idle: the server ends after so many seconds without work and starts again with the next image (it is back in 3 s), for models that
    share the graphics memory with Qwen and for computers with little memory; later: it only starts with the first image."""
    START = 180                                         # s until the server is ready (measured 5 s, longer the first time)
    RESTARTS = 3                                       # so many times per run
    idle, sleeping, ended, busy, used = None, False, False, 0, 0.0      # sleeping: ended for want of work; busy: images being read; used: when the last one was finished

    def __init__(self, server, model, vision_part, *, task, context, image_max, tile, time_limit, options, fallback=None, environment=None, slots=1, idle=None,
                 later=False):
        self.files, self.task, self.context, self.image_max, self.tile, self.time_limit = (server, model, vision_part), task, context, image_max, tile, time_limit
        self.options, self.environment, self.fallback, self.fell_back = options, environment or {}, fallback, False
        self.proc, self.job, self.restarts = None, None, 0
        self.slots, self.blocks, self.repair, self.starts = slots, ThreadPoolExecutor(slots), threading.Lock(), 0
        self.idle, self.sleeping, self.used = idle, later, time.monotonic()
        if not later:
            self._start()
        if idle:
            threading.Thread(target=self._rest, daemon=True).start()

    def rest(self, unused=0):
        """End the server if it is not reading anything and nobody has needed it for so many seconds; it starts again with the next image"""
        with self.repair:
            if not self.sleeping and not self.ended and not self.busy and time.monotonic() - self.used >= unused:
                self._kill()
                self.sleeping = True

    def _rest(self):
        while not self.ended:
            time.sleep(self.idle / 4)
            self.rest(self.idle)

    @contextlib.contextmanager
    def _awake(self):
        """While an image is being read, the server is there"""
        with self.repair:
            if self.ended:
                raise RuntimeError("closed")
            if self.sleeping:
                self._start()
                self.sleeping = False
                self.wait_ready()
            self.busy += 1
        try:
            yield
        finally:
            with self.repair:
                self.busy, self.used = self.busy - 1, time.monotonic()

    def _start(self):
        self._kill()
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
             "--no-ui", "--no-slots", "-np", str(self.slots), "-c", str(self.context * self.slots),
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
        if self.sleeping:
            return
        try:
            self._wait()
        except RuntimeError:
            if self.fallback is None:
                raise
            self._fall_back()

    def _fall_back(self):
        n, self.fallback, self.fell_back = self.fallback, None, True
        self.options, self.environment, self.time_limit, self.slots = n["options"], n["environment"], n["time_limit"], 1
        self._start()
        self._wait()

    def _wait(self):
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.START:
            if self.proc.poll() is not None:
                raise RuntimeError(f"llama-server exited during startup (code {self.proc.returncode})")
            try:
                if self._fetch("/health").status == 200:
                    if "none" not in self.options:          # (on the processor it would need all of it again right away)
                        give_back(self.proc._handle)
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
        with self._awake():
            while True:
                starts = self.starts
                try:
                    return action()
                except urllib.error.HTTPError:          # the server is alive but cannot read this image
                    if self.fallback is None:
                        return otherwise
                    self._repair(starts)
                except (OSError, ValueError, KeyError, IndexError):
                    self._repair(starts)

    def _repair(self, starts):
        """Restart the server or continue on the processor. All the blocks that were being read notice that something is wrong; only the first one repairs it"""
        with self.repair:
            if starts != self.starts or self.ended:
                if self.ended:
                    raise RuntimeError("closed")
                return
            if self.fallback is not None:
                self._fall_back()
            else:
                if self.restarts >= self.RESTARTS:
                    raise RuntimeError("llama-server keeps crashing")
                self.restarts += 1
                self._start()
                self.wait_ready()
            self.starts += 1

    def read(self, images, task=None, sure=False):
        """[image of a block (BGR)] -> [text], with sure [(text, how sure the model is of it)]"""
        return list(self.blocks.map(lambda image: self._reliably(lambda: self._block(image, task or self.task, sure), ("", 0.0) if sure else ""), images))

    PROBABILITIES = dict(logprobs=True, top_logprobs=1)

    @staticmethod
    def _sureness(answer):
        """(mean probability of the tokens of an answer from 0 to 1, their number)"""
        p = [-20.0 if t.get("logprob") is None else t["logprob"] for t in ((answer.get("logprobs") or {}).get("content") or [])]      # (JSON: null for minus infinity)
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
        self.ended = True
        self._kill()

    def _kill(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
        if self.job is not None:
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self.job))
        self.proc = self.job = None
