"""ai/runtime/task_manager.py - Job-Object-contained background process & dev-server manager.

Allows the unified agent loop to launch dev servers, builds, or long-running watchers
(`start_background`), inspect live output & exit status (`check_task`), and cleanly tear
down the entire process tree (`stop_task`) using Windows Kernel Job Objects (`ProcessJob`).
"""
from __future__ import annotations

import atexit
from collections import deque
from dataclasses import dataclass, field
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from core.job_object import ProcessJob

DEFAULT_MAX_ACTIVE_TASKS = 8
DEFAULT_MAX_HISTORY = 24
DEFAULT_RING_LINES = 400


def _is_within_workspace(candidate: Path, workspace_root: Path) -> bool:
    try:
        candidate.resolve(strict=False).relative_to(workspace_root.resolve(strict=False))
        return True
    except ValueError:
        return False


def _resolve_argv(raw_command: str) -> list[str]:
    """Parse ``raw_command`` into a ``shell=False`` argv list, resolving Python/PATH tools."""
    text = (raw_command or "").strip()
    if not text:
        raise ValueError("Background command cannot be empty.")
    try:
        tokens = shlex.split(text, posix=(os.name != "nt"))
    except ValueError as exc:
        raise ValueError(f"Could not parse command: {exc}") from exc

    cleaned: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
            tok = tok[1:-1]
        if tok:
            cleaned.append(tok)
    if cleaned and cleaned[0].lower() in {"run", "exec", "native"}:
        cleaned = cleaned[1:]
    if not cleaned:
        raise ValueError("Background command cannot be empty.")

    prog_raw = cleaned[0]
    prog_low = Path(prog_raw).name.lower()
    if prog_low in {"python", "python3", "py", "python.exe", "python3.exe"}:
        cleaned[0] = sys.executable
    elif not Path(prog_raw).is_absolute():
        resolved = shutil.which(prog_raw)
        if resolved:
            cleaned[0] = resolved
    return cleaned


@dataclass
class ManagedBackgroundTask:
    """State and bounded ring buffer for one managed background process."""

    task_id: str
    command: str
    cwd: Path
    process: subprocess.Popen[str]
    job: ProcessJob
    started_at: float
    label: str = ""
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=DEFAULT_RING_LINES))
    lock: threading.Lock = field(default_factory=threading.Lock)
    ended_at: float | None = None
    _reader_thread: threading.Thread | None = None

    def poll_status(self) -> tuple[str, int | None]:
        rc = self.process.poll()
        if rc is not None and self.ended_at is None:
            self.ended_at = time.monotonic()
        return ("running" if rc is None else "exited"), rc

    def append_line(self, text: str) -> None:
        cleaned = text.rstrip("\r\n")
        with self.lock:
            self.lines.append(cleaned)

    def tail_text(self, tail_lines: int = 40, max_chars: int = 6000) -> str:
        n = max(1, min(200, int(tail_lines or 40)))
        with self.lock:
            slice_lines = list(self.lines)[-n:]
        joined = "\n".join(slice_lines).strip()
        if len(joined) > max_chars:
            joined = "...[truncated]\n" + joined[-max_chars:]
        return joined or "(no output yet)"

    def to_summary(self, *, tail_lines: int = 40) -> dict[str, Any]:
        status, rc = self.poll_status()
        elapsed = (self.ended_at if self.ended_at is not None else time.monotonic()) - self.started_at
        return {
            "task_id": self.task_id,
            "label": self.label,
            "command": self.command,
            "cwd": str(self.cwd),
            "pid": self.process.pid,
            "status": status,
            "exit_code": rc,
            "elapsed_seconds": round(max(0.0, elapsed), 2),
            "output_tail": self.tail_text(tail_lines=tail_lines),
        }


class BackgroundTaskManager:
    """Thread-safe registry for Job-Object-contained background commands and dev servers."""

    def __init__(self, *, max_active: int = DEFAULT_MAX_ACTIVE_TASKS) -> None:
        self._lock = threading.Lock()
        self._counter = 0
        self._max_active = max(1, int(max_active))
        self._tasks: dict[str, ManagedBackgroundTask] = {}

    def _pump_output(self, task: ManagedBackgroundTask) -> None:
        stream = task.process.stdout
        if stream is None:
            return
        try:
            for line in iter(stream.readline, ""):
                if not line:
                    break
                task.append_line(line)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass
            task.poll_status()

    def _prune_locked(self) -> None:
        if len(self._tasks) <= DEFAULT_MAX_HISTORY:
            return
        exited = [
            tid for tid, item in self._tasks.items()
            if item.poll_status()[0] == "exited"
        ]
        while len(self._tasks) > DEFAULT_MAX_HISTORY and exited:
            old_id = exited.pop(0)
            old = self._tasks.pop(old_id, None)
            if old is not None:
                old.job.close()

    def start_task(
        self,
        command: str,
        *,
        cwd: Path | str,
        workspace_root: Path | str,
        allow_outside_workspace: bool = False,
        label: str = "",
        initial_wait: float = 0.25,
    ) -> dict[str, Any]:
        """Spawn ``command`` inside a kill-on-close Job Object and return its summary."""
        root = Path(workspace_root).resolve(strict=False)
        target_cwd = Path(cwd).resolve(strict=False)
        if not target_cwd.is_dir():
            raise ValueError(f"Working directory does not exist: {target_cwd}")
        if not allow_outside_workspace and not _is_within_workspace(target_cwd, root):
            raise ValueError(f"Blocked working directory outside workspace ({root}): {target_cwd}")

        argv = _resolve_argv(command)

        with self._lock:
            active_count = sum(1 for item in self._tasks.values() if item.poll_status()[0] == "running")
            if active_count >= self._max_active:
                raise RuntimeError(
                    f"Active background task limit ({self._max_active}) reached. Stop an existing task first."
                )

        job = ProcessJob()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(target_cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                shell=False,
                creationflags=creationflags,
            )
        except Exception as exc:
            job.close()
            raise RuntimeError(f"Could not start background command `{command}`: {exc}") from exc

        job.assign(proc.pid)

        with self._lock:
            self._counter += 1
            task_id = f"bg_{self._counter}"
            task = ManagedBackgroundTask(
                task_id=task_id,
                command=command.strip(),
                cwd=target_cwd,
                process=proc,
                job=job,
                started_at=time.monotonic(),
                label=label.strip() or command.strip()[:60],
            )
            reader = threading.Thread(
                target=self._pump_output,
                args=(task,),
                name=f"riftshell-{task_id}",
                daemon=True,
            )
            task._reader_thread = reader
            self._tasks[task_id] = task
            self._prune_locked()
            reader.start()

        wait_cap = max(0.0, min(2.0, float(initial_wait or 0.0)))
        if wait_cap > 0:
            deadline = time.monotonic() + wait_cap
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                with task.lock:
                    if task.lines:
                        break
                time.sleep(0.05)

        return task.to_summary(tail_lines=30)

    def check_task(
        self,
        task_id: str,
        *,
        tail_lines: int = 40,
        wait_seconds: float = 0.0,
    ) -> dict[str, Any] | None:
        """Inspect status and recent output for ``task_id``, optionally waiting briefly."""
        with self._lock:
            task = self._tasks.get((task_id or "").strip())
        if task is None:
            return None

        wait_cap = max(0.0, min(10.0, float(wait_seconds or 0.0)))
        if wait_cap > 0 and task.process.poll() is None:
            deadline = time.monotonic() + wait_cap
            while time.monotonic() < deadline:
                if task.process.poll() is not None:
                    break
                time.sleep(0.1)

        return task.to_summary(tail_lines=tail_lines)

    def list_tasks(self) -> list[dict[str, Any]]:
        """Return summaries of all tracked background tasks (newest first)."""
        with self._lock:
            items = list(self._tasks.values())
        return [item.to_summary(tail_lines=5) for item in reversed(items)]

    def has_task(self, task_id: str) -> bool:
        with self._lock:
            return (task_id or "").strip() in self._tasks

    def stop_task(self, task_id: str) -> tuple[bool, str]:
        """Terminate ``task_id`` and its entire Job-Object process tree."""
        tid = (task_id or "").strip()
        with self._lock:
            task = self._tasks.get(tid)
        if task is None:
            return False, f"Unknown background task '{task_id}'."

        status, rc = task.poll_status()
        if status == "running":
            task.job.terminate(exit_code=1)
            if task.process.poll() is None:
                try:
                    task.process.terminate()
                    task.process.wait(timeout=2.0)
                except Exception:
                    try:
                        task.process.kill()
                        task.process.wait(timeout=1.0)
                    except Exception:
                        pass
            status, rc = task.poll_status()
        task.job.close()
        if task._reader_thread and task._reader_thread.is_alive():
            task._reader_thread.join(timeout=0.4)
        tail = task.tail_text(tail_lines=20)
        return True, f"Stopped `{tid}` ({task.command}) · status={status}, exit_code={rc}\n{tail}"

    def stop_all(self) -> int:
        """Stop every active background task and release Job Objects."""
        with self._lock:
            ids = list(self._tasks.keys())
        stopped = 0
        for tid in ids:
            ok, _ = self.stop_task(tid)
            if ok:
                stopped += 1
        return stopped


_GLOBAL_TASK_MANAGER: BackgroundTaskManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_background_task_manager() -> BackgroundTaskManager:
    global _GLOBAL_TASK_MANAGER
    with _MANAGER_LOCK:
        if _GLOBAL_TASK_MANAGER is None:
            _GLOBAL_TASK_MANAGER = BackgroundTaskManager()
            atexit.register(cleanup_background_tasks)
        return _GLOBAL_TASK_MANAGER


def cleanup_background_tasks() -> None:
    global _GLOBAL_TASK_MANAGER
    with _MANAGER_LOCK:
        mgr = _GLOBAL_TASK_MANAGER
    if mgr is not None:
        try:
            mgr.stop_all()
        except Exception:
            pass
