"""Run a command as the human (bash -lc), stream its output, enforce a timeout, keep the last 64 KiB.

The text of the command is passed to bash untouched. Thread-safe: request threads may call
start/running/follow concurrently.
"""
import codecs
import os
import signal
import subprocess
import threading
from typing import Callable, Iterator

TAIL_BYTES = 65536
KILL_GRACE_S = 5


class AlreadyRunning(Exception):
    pass


class Run:
    def __init__(self, key: tuple[int, int], run_id: int):
        self.key = key
        self.run_id = run_id
        self.exit_code: int | None = None
        self.timed_out = False
        self.done = threading.Event()
        self._cv = threading.Condition()
        self._buf = ""
        self._base = 0  # absolute offset of _buf[0]

    def _append(self, text: str) -> None:
        with self._cv:
            self._buf += text
            if len(self._buf) > TAIL_BYTES:
                drop = len(self._buf) - TAIL_BYTES
                self._buf = self._buf[drop:]
                self._base += drop
            self._cv.notify_all()

    def _finish(self, exit_code: int, timed_out: bool) -> None:
        with self._cv:
            self.exit_code = exit_code
            self.timed_out = timed_out
            self.done.set()
            self._cv.notify_all()

    def tail(self) -> str:
        with self._cv:
            return self._buf

    def follow(self, start: int = 0) -> Iterator[tuple[int, str]]:
        """Yield (offset, chunk) from `start` (or the oldest retained byte) until the run is done."""
        pos = start
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self.done.is_set() or self._base + len(self._buf) > pos)
                end = self._base + len(self._buf)
                if end > pos:
                    pos = max(pos, self._base)
                    chunk = self._buf[pos - self._base:]
                    offset, pos = pos, end
                else:
                    return  # done and nothing left
            yield offset, chunk


class Runner:
    def __init__(self, timeout_s: float, cwd: str = os.path.expanduser("~")):
        self.timeout_s = timeout_s
        self.cwd = cwd
        self._lock = threading.Lock()
        self._running: dict[tuple[int, int], Run] = {}

    def running(self, key) -> Run | None:
        with self._lock:
            return self._running.get(key)

    def start(self, key, run_id: int, cmd: str, on_done: Callable[[Run], None]) -> Run:
        with self._lock:
            if key in self._running:
                raise AlreadyRunning(key)
            run = Run(key, run_id)
            self._running[key] = run
        try:
            proc = subprocess.Popen(["bash", "-lc", cmd], cwd=self.cwd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except BaseException:
            with self._lock:
                self._running.pop(key, None)
            raise
        threading.Thread(target=self._supervise, args=(run, proc, on_done), daemon=True).start()
        return run

    def _read(self, run: Run, proc: subprocess.Popen) -> None:
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        fd = proc.stdout.fileno()
        while True:
            try:
                data = os.read(fd, 65536)
            except OSError:
                break
            if not data:
                break
            text = dec.decode(data)
            if text:
                run._append(text)
        text = dec.decode(b"", final=True)
        if text:
            run._append(text)

    def _killpg(self, proc: subprocess.Popen, sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _supervise(self, run: Run, proc: subprocess.Popen, on_done) -> None:
        reader = threading.Thread(target=self._read, args=(run, proc), daemon=True)
        reader.start()
        timed_out = False
        try:
            proc.wait(timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._killpg(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                pass
            # Kill the whole group regardless: children may outlive a bash that exited on TERM.
            self._killpg(proc, signal.SIGKILL)
            proc.wait()
        # A backgrounded grandchild can hold the pipe open; don't wait on it forever.
        reader.join(KILL_GRACE_S)
        if not reader.is_alive():  # closing under a blocked reader risks fd reuse
            proc.stdout.close()
        run._finish(-1 if timed_out else proc.returncode, timed_out)
        with self._lock:
            self._running.pop(run.key, None)
        try:
            on_done(run)
        except Exception:
            pass
