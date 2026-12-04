"""ai/runtime/state_store.py - Crash-resilient SQLite (WAL) state store for runs & checkpoints.

Persists multi-step `AgentRun` trajectories, tool/command observations, taint levels,
and workspace checkpoint metadata using short-lived WAL transactions so Windows file
handles are never leaked across directory operations or test teardowns.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any


@dataclass(frozen=True)
class StepRecord:
    """Persisted step within an `AgentRun`."""

    step_index: int
    action_type: str
    command: str
    tool_name: str
    files: tuple[str, ...]
    message: str
    status: str
    success: bool | None
    output_excerpt: str
    created_at: str


@dataclass(frozen=True)
class RunRecord:
    """Persisted `AgentRun` header with optional hydrated step timeline."""

    run_id: str
    objective: str
    status: str
    mode_name: str
    max_steps: int
    steps_completed: int
    taint_level: int
    taint_summary: str
    cwd: str
    created_at: str
    updated_at: str
    steps: tuple[StepRecord, ...] = ()


@dataclass(frozen=True)
class CheckpointRecord:
    """Metadata for a manual or automatic SHA-256 workspace checkpoint."""

    checkpoint_id: str
    label: str
    kind: str  # "manual" | "auto_ai_write"
    run_id: str
    workspace_root: str
    backup_dir: str
    file_count: int
    rolled_back: bool
    created_at: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunStateStore:
    """Thread-safe SQLite WAL state store for durable agent runs and checkpoints."""

    def __init__(self, workspace_root: Path | str, db_path: Path | str | None = None) -> None:
        self._lock = RLock()
        self.workspace_root = Path(workspace_root).resolve(strict=False)
        if db_path is not None:
            self.db_path = Path(db_path).resolve(strict=False)
        else:
            self.db_path = self.workspace_root / ".riftshell_state" / "runtime.sqlite3"
        self._active_db_path: Path = self.db_path
        self._initialized = False

    def _has_db(self) -> bool:
        for candidate in (self._active_db_path, self.db_path):
            try:
                if candidate.is_file():
                    self._active_db_path = candidate
                    return True
            except OSError:
                continue
        return False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        try:
            self._active_db_path.parent.mkdir(parents=True, exist_ok=True)
            target = self._active_db_path
        except OSError:
            fallback_dir = Path(tempfile.gettempdir()) / "riftshell_state"
            fallback_dir.mkdir(parents=True, exist_ok=True)
            target = fallback_dir / "runtime.sqlite3"
            self._active_db_path = target

        conn = sqlite3.connect(str(target), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            if not self._initialized:
                self._ensure_schema(conn)
                self._initialized = True
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                objective TEXT NOT NULL,
                status TEXT NOT NULL,
                mode_name TEXT NOT NULL,
                max_steps INTEGER NOT NULL,
                steps_completed INTEGER NOT NULL DEFAULT 0,
                taint_level INTEGER NOT NULL DEFAULT 0,
                taint_summary TEXT NOT NULL DEFAULT '',
                cwd TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS run_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                step_index INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                command TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL DEFAULT '',
                files_json TEXT NOT NULL DEFAULT '[]',
                message TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                success INTEGER,
                output_excerpt TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_run_steps_run_id ON run_steps(run_id, step_index);

            CREATE TABLE IF NOT EXISTS checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                kind TEXT NOT NULL,
                run_id TEXT NOT NULL DEFAULT '',
                workspace_root TEXT NOT NULL,
                backup_dir TEXT NOT NULL,
                file_count INTEGER NOT NULL DEFAULT 0,
                manifest_json TEXT NOT NULL DEFAULT '[]',
                rolled_back INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_checkpoints_created ON checkpoints(created_at DESC);
            """
        )

    def start_run(
        self,
        objective: str,
        *,
        mode_name: str = "Balanced",
        max_steps: int = 8,
        cwd: str = "",
        run_id: str | None = None,
    ) -> str:
        """Create a new durable run row and return its `run_id`."""
        rid = run_id or (
            "run_" + datetime.now().strftime("%Y%m%d_%H%M%S") + f"_{uuid.uuid4().hex[:8]}"
        )
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs (
                    run_id, objective, status, mode_name, max_steps,
                    steps_completed, taint_level, taint_summary, cwd, created_at, updated_at
                ) VALUES (?, ?, 'running', ?, ?, 0, 0, '', ?, ?, ?)
                """,
                (rid, objective[:2000], mode_name, int(max_steps), str(cwd), now, now),
            )
        return rid

    def record_step_planned(
        self,
        run_id: str,
        *,
        step_index: int,
        action_type: str,
        command: str = "",
        tool_name: str = "",
        files: list[str] | tuple[str, ...] = (),
        message: str = "",
        taint_level: int = 0,
        taint_summary: str = "",
    ) -> None:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO run_steps (
                    run_id, step_index, action_type, command, tool_name,
                    files_json, message, status, success, output_excerpt, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'planned', NULL, '', ?)
                """,
                (
                    run_id,
                    int(step_index),
                    action_type,
                    command[:1000],
                    tool_name[:120],
                    json.dumps(list(files)),
                    message[:1000],
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE runs
                SET taint_level = MAX(taint_level, ?),
                    taint_summary = CASE WHEN ? != '' THEN ? ELSE taint_summary END,
                    updated_at = ?
                WHERE run_id = ?
                """,
                (int(taint_level), taint_summary[:400], taint_summary[:400], now, run_id),
            )

    def record_step_observed(
        self,
        run_id: str,
        *,
        step_index: int,
        success: bool,
        output_excerpt: str,
        taint_level: int = 0,
        taint_summary: str = "",
    ) -> None:
        now = _utc_now()
        status = "executed" if success else "failed"
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE run_steps
                SET status = ?, success = ?, output_excerpt = ?
                WHERE run_id = ? AND step_index = ?
                """,
                (status, 1 if success else 0, output_excerpt[-4000:], run_id, int(step_index)),
            )
            conn.execute(
                """
                UPDATE runs
                SET steps_completed = MAX(steps_completed, ?),
                    taint_level = MAX(taint_level, ?),
                    taint_summary = CASE WHEN ? != '' THEN ? ELSE taint_summary END,
                    updated_at = ?
                WHERE run_id = ?
                """,
                (
                    int(step_index),
                    int(taint_level),
                    taint_summary[:400],
                    taint_summary[:400],
                    now,
                    run_id,
                ),
            )

    def finish_run(
        self,
        run_id: str,
        *,
        status: str = "completed",
        taint_level: int = 0,
        taint_summary: str = "",
    ) -> None:
        now = _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET status = ?,
                    taint_level = MAX(taint_level, ?),
                    taint_summary = CASE WHEN ? != '' THEN ? ELSE taint_summary END,
                    updated_at = ?
                WHERE run_id = ?
                """,
                (status, int(taint_level), taint_summary[:400], taint_summary[:400], now, run_id),
            )

    def get_run(self, run_id_or_prefix: str) -> RunRecord | None:
        if not self._has_db():
            return None
        query = run_id_or_prefix.strip()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ? OR run_id LIKE ? ORDER BY created_at DESC LIMIT 1",
                (query, f"{query}%"),
            ).fetchone()
            if row is None:
                return None
            step_rows = conn.execute(
                "SELECT * FROM run_steps WHERE run_id = ? ORDER BY step_index ASC, id ASC",
                (row["run_id"],),
            ).fetchall()

        steps = tuple(
            StepRecord(
                step_index=int(s["step_index"]),
                action_type=str(s["action_type"]),
                command=str(s["command"]),
                tool_name=str(s["tool_name"]),
                files=tuple(json.loads(s["files_json"] or "[]")),
                message=str(s["message"]),
                status=str(s["status"]),
                success=(None if s["success"] is None else bool(s["success"])),
                output_excerpt=str(s["output_excerpt"]),
                created_at=str(s["created_at"]),
            )
            for s in step_rows
        )
        return self._row_to_run(row, steps=steps)

    def list_runs(self, limit: int = 15) -> list[RunRecord]:
        if not self._has_db():
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(200, int(limit))),),
            ).fetchall()
        return [self._row_to_run(r) for r in rows]

    @staticmethod
    def _row_to_run(row: sqlite3.Row, steps: tuple[StepRecord, ...] = ()) -> RunRecord:
        return RunRecord(
            run_id=str(row["run_id"]),
            objective=str(row["objective"]),
            status=str(row["status"]),
            mode_name=str(row["mode_name"]),
            max_steps=int(row["max_steps"]),
            steps_completed=int(row["steps_completed"]),
            taint_level=int(row["taint_level"]),
            taint_summary=str(row["taint_summary"]),
            cwd=str(row["cwd"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            steps=steps,
        )

    def register_checkpoint(
        self,
        *,
        checkpoint_id: str,
        label: str,
        kind: str,
        workspace_root: Path | str,
        backup_dir: Path | str,
        manifest: list[dict[str, Any]],
        run_id: str = "",
        created_at: str | None = None,
    ) -> None:
        ts = created_at or _utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO checkpoints (
                    checkpoint_id, label, kind, run_id, workspace_root,
                    backup_dir, file_count, manifest_json, rolled_back, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    checkpoint_id,
                    label[:200],
                    kind,
                    run_id,
                    str(workspace_root),
                    str(backup_dir),
                    len(manifest),
                    json.dumps(manifest, ensure_ascii=False),
                    ts,
                ),
            )

    def mark_checkpoint_rolled_back(self, checkpoint_id: str) -> None:
        if not self._has_db():
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE checkpoints SET rolled_back = 1 WHERE checkpoint_id = ?",
                (checkpoint_id,),
            )

    def list_checkpoints(self, limit: int = 30) -> list[CheckpointRecord]:
        if not self._has_db():
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM checkpoints ORDER BY created_at DESC LIMIT ?",
                (max(1, min(200, int(limit))),),
            ).fetchall()
        return [
            CheckpointRecord(
                checkpoint_id=str(r["checkpoint_id"]),
                label=str(r["label"]),
                kind=str(r["kind"]),
                run_id=str(r["run_id"]),
                workspace_root=str(r["workspace_root"]),
                backup_dir=str(r["backup_dir"]),
                file_count=int(r["file_count"]),
                rolled_back=bool(r["rolled_back"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]
