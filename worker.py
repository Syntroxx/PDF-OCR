"""Recognition in a process of its own: the window stays responsive while pages are calculated and files written, and a crash there does not take
it down.

For this the program starts itself once more with --worker (main). Jobs and messages are JSON lines on standard input and output:
  there    {"read": [source, target], "opts": {…}, "language": "de"}, {"cancel": true}, {"end": true} (close the reader services)
  back     {"ready": true}, then for each job any number of {"log": …}, {"progress": [done, pages]}, {"active": [[…], …]} and
           finally {"done": [pages, words]} or {"error": text, "trace": traceback or ""}
If the window ends, the input breaks off and the process ends together with its reader services."""

import json
import os
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import engine
import language
from language import T

COMMAND = [sys.executable, "--worker"] if getattr(sys, "frozen", False) else [sys.executable, "-X", "utf8", str(Path(__file__).with_name("pdf_ocr.py")), "--worker"]


class Unexpected(Exception):
    """An error nobody expected; trace: its traceback from the other process"""

    def __init__(self, text, trace):
        super().__init__(text)
        self.trace = trace


class Worker:
    """The process as the window sees it. It starts when needed (or in advance with start), stays for further runs and is replaced if it fails.
    If it cannot be started at all, recognition runs here in this process.
    tmp: folder for its temporary files (images of the pages). If it is killed, it does not remove them itself; whoever created the folder then
    deletes them."""
    CANCEL_WITHIN = 15                                          # seconds after which a cancelled process is killed

    def __init__(self, tmp=None):
        self.environment = dict(os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp))) if tmp else None
        self.proc, self.here, self.session = None, False, None
        self.job = None                                         # stands for the file being read
        self.cancelled, self.lock = threading.Event(), threading.Lock()

    def start(self):
        with self.lock:
            if self.here or self.proc is not None and self.proc.poll() is None:
                return
            try:
                self.proc = subprocess.Popen(COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                             creationflags=engine.NO_WINDOW, env=self.environment)
                self.proc.ready = False
            except OSError:
                self.proc, self.here = None, True

    def _send(self, **message):
        with self.lock:                                       # cancelling comes from another thread
            self.proc.stdin.write((json.dumps(message) + "\n").encode("ascii"))
            self.proc.stdin.flush()

    def read(self, src, dst, log, progress, activity, **opts):
        """Like engine.process_pdf; blocks until the file is finished. OcrError and Unexpected as there, even if the process fails."""
        self.start()
        if not self.here:
            self.job = object()
            try:
                self._send(read=[str(src), str(dst)], opts=opts, language=language.active_language())
                if self.cancelled.is_set():                       # came just now; otherwise the job would have cancelled it out
                    self._send(cancel=True)
                for line in self.proc.stdout:
                    m = json.loads(line)
                    if "log" in m:
                        log(m["log"])
                    elif "progress" in m:
                        progress(*m["progress"])
                    elif "active" in m:
                        activity([engine.Activity(*a) for a in m["active"]])
                    elif "ready" in m:
                        self.proc.ready = True
                    elif "done" in m:
                        return tuple(m["done"])
                    elif "error" in m:
                        raise Unexpected(m["error"], m["trace"]) if m["trace"] else engine.OcrError(m["error"])
            except (OSError, ValueError):                       # connection lost
                pass
            finally:
                self.job = None
            came_up, self.proc = self.proc.ready, None
            if came_up or self.cancelled.is_set():
                raise engine.OcrError(T("Canceled") if self.cancelled.is_set() else T("Recognition ended unexpectedly."))
            self.here = True                                    # does not start here (prevented by antivirus software, for example)
        self.session = self.session or engine.ReadingSession()
        return engine.process_pdf(src, dst, log=log, progress=progress, activity=activity, cancel=self.cancelled.is_set, session=self.session, **opts)

    def begin(self):
        """Before the first read() of a run"""
        self.cancelled.clear()

    def end_run(self):
        """After the last read(): the reader services free their memory, the process stays for the next run"""
        if self.session:
            self.session.close()
            self.session = None
        self._try_send(end=True)

    def cancel(self):
        self.cancelled.set()
        self._try_send(cancel=True)
        if self.job:
            brake = threading.Timer(self.CANCEL_WITHIN, self._kill_stuck, (self.job,))
            brake.daemon = True
            brake.start()

    def _kill_stuck(self, job):
        """The process is still at the file that was cancelled: drawing a damaged page, for example, cannot be interrupted"""
        proc = self.proc
        if self.job is job and proc is not None:
            proc.kill()                                         # read() notices the end of the output; the next run gets a new process

    def _try_send(self, **message):
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                self._send(**message)
            except (OSError, ValueError, AttributeError):
                pass

    def shut_down(self, seconds=3):
        """End together with the program; kill it if necessary"""
        self.cancel()
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                proc.stdin.close()
                proc.wait(seconds)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                proc.kill()


# ---------------------------------------------------------------------------------------- in the other process
def _channel(number, kind):
    """Standard input or output as a binary file, even in an .exe without a console (where sys.stdin and sys.stdout are None)"""
    import ctypes
    import msvcrt
    k = ctypes.windll.kernel32
    k.GetStdHandle.restype = ctypes.c_void_p
    return os.fdopen(msvcrt.open_osfhandle(k.GetStdHandle(number), os.O_BINARY | (os.O_RDONLY if kind == "rb" else 0)), kind, buffering=-1 if kind == "rb" else 0)


def main():
    incoming, outgoing = _channel(-10, "rb"), _channel(-11, "wb")
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")        # nothing else may get into the channel
    cancelled, jobs, lock = threading.Event(), queue.Queue(), threading.Lock()

    def send(**message):
        with lock:
            outgoing.write((json.dumps(message, default=float) + "\n").encode("ascii"))      # float: numbers from numpy

    def listen():
        for line in incoming:
            m = json.loads(line)
            if "cancel" in m:
                cancelled.set()
            else:
                if "read" in m:                                 # here, not only when it is processed: a cancellation after this should count
                    cancelled.clear()
                jobs.put(m)
        cancelled.set()                                           # the window is gone
        jobs.put(None)
        threading.Timer(20, os._exit, (1,)).start()             # in case something hangs
    threading.Thread(target=listen, daemon=True).start()
    send(ready=True)
    session = engine.ReadingSession()
    while (m := jobs.get()) is not None:
        if "end" in m:
            session.close()
            continue
        language.choose_language(m["language"])
        try:
            send(done=engine.process_pdf(*map(Path, m["read"]), log=lambda t: send(log=t), progress=lambda *a: send(progress=a),
                                            activity=lambda a: send(active=a), cancel=cancelled.is_set, session=session, **m["opts"]))
        except engine.OcrError as e:
            send(error=str(e), trace="")
        except Exception as e:                                  # noqa: BLE001 – the window shows it
            send(error=str(e) or type(e).__name__, trace=traceback.format_exc())
    session.close()
    os._exit(0)
