"""Bounded subprocess output and cooperative cancellation for agent diagnostics."""
from __future__ import annotations

import codecs
import os
import queue
import signal
import subprocess
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from core.job_object import ProcessJob

_context: ContextVar[tuple] = ContextVar("agent_process_context", default=(None, None))


@contextmanager
def process_context(cancelled=None, emit=None):
    token = _context.set((cancelled, emit))
    try:
        yield
    finally:
        _context.reset(token)


@dataclass(frozen=True)
class ProcessResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    cancelled: bool = False
    timed_out: bool = False

    @property
    def output(self) -> str:
        parts = [self.stdout.strip()] if self.stdout.strip() else []
        if self.stderr.strip():
            parts.append("[stderr]\n" + self.stderr.strip())
        return "\n".join(parts) or "(no output)"


def run_process(argv: list[str], cwd: Path, *, timeout: float = 30,
                max_chars: int = 6000, cancelled=None, emit=None) -> ProcessResult:
    inherited_cancel, inherited_emit = _context.get()
    cancelled = cancelled or inherited_cancel
    emit = emit or inherited_emit
    if cancelled and cancelled():
        return ProcessResult(130, stderr="Command cancelled before execution.", cancelled=True)
    max_chars = max(256, max_chars)
    job = ProcessJob()
    try:
        proc = subprocess.Popen(
            argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    except OSError as exc:
        job.close()
        return ProcessResult(127, stderr=f"Command unavailable: {exc}")
    assigned = job.assign(proc.pid)
    chunks: queue.Queue = queue.Queue(maxsize=64)
    reader_stop = threading.Event()

    def put(item):
        while not reader_stop.is_set():
            try:
                chunks.put(item, timeout=0.05)
                return
            except queue.Full:
                continue

    def read(pipe, channel):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while not reader_stop.is_set():
                data = pipe.read1(4096)
                if not data:
                    break
                put((channel, decoder.decode(data)))
            tail = decoder.decode(b"", final=True)
            if tail:
                put((channel, tail))
        finally:
            pipe.close()
            put((channel, None))

    readers = [threading.Thread(target=read, args=(pipe, channel), daemon=True)
               for channel, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr))]
    for reader in readers:
        reader.start()
    tails = {"stdout": "", "stderr": ""}
    totals = {"stdout": 0, "stderr": 0}
    ended = 0
    started = last_emit = monotonic()
    live = ""
    interrupted = timed_out = False

    def kill_tree():
        if assigned:
            job.terminate()
        elif os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            # Fallback for hosts where assigning a nested Windows Job is denied.
            try:
                import psutil

                parent = psutil.Process(proc.pid)
                for child in parent.children(recursive=True):
                    try:
                        child.kill()
                    except psutil.Error:
                        pass
                parent.kill()
            except (ImportError, OSError):
                proc.kill()
            except psutil.Error:
                proc.kill()

    def publish():
        nonlocal live, last_emit
        if live and emit:
            try:
                emit("output", live[-4096:])
            except Exception:
                pass
        live = ""
        last_emit = monotonic()

    try:
        while ended < 2:
            interrupted = bool(cancelled and cancelled())
            timed_out = monotonic() - started >= timeout
            if interrupted or timed_out:
                kill_tree()
                break
            try:
                channel, chunk = chunks.get(timeout=0.05)
                if chunk is None:
                    ended += 1
                else:
                    totals[channel] += len(chunk)
                    tails[channel] = (tails[channel] + chunk)[-max_chars:]
                    live = (live + chunk)[-4096:]
            except queue.Empty:
                pass
            if monotonic() - last_emit >= 0.1:
                publish()
        # A process can close its pipes before exiting; cancellation still applies.
        while proc.poll() is None and not (interrupted or timed_out):
            interrupted = bool(cancelled and cancelled())
            timed_out = monotonic() - started >= timeout
            if interrupted or timed_out:
                kill_tree()
                break
            try:
                proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            kill_tree()
        job.close()
        reader_stop.set()
        for reader in readers:
            reader.join(timeout=0.5)
        # Preserve output already read before timeout/cancellation.
        while not chunks.empty():
            channel, chunk = chunks.get_nowait()
            if chunk:
                totals[channel] += len(chunk)
                tails[channel] = (tails[channel] + chunk)[-max_chars:]
        publish()
    for channel in tails:
        if totals[channel] > max_chars:
            tails[channel] = "[earlier output truncated]\n" + tails[channel]
    if interrupted or timed_out:
        tails["stderr"] += "\nCommand cancelled." if interrupted else f"\nCommand timed out after {timeout}s."
    return ProcessResult(130 if interrupted else 124 if timed_out else proc.returncode,
                         tails["stdout"], tails["stderr"], interrupted, timed_out)
