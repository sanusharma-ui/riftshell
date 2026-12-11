"""Bounded task state shared by the desktop planner and execution callbacks."""
from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from ai.actions import AgentAction
from ai.modes import OrbitMode
from ai.security.taint import TaintTracker

if TYPE_CHECKING:
    from ai.runtime.state_store import RunStateStore


@dataclass
class AgentRun:
    objective: str
    max_steps: int = 8
    planner: object = None
    mode: OrbitMode | None = None
    observations: list[dict] = field(default_factory=list)
    pending: AgentAction | None = None
    stopped: bool = False
    steps: int = 0
    taint: TaintTracker = field(default_factory=TaintTracker)
    state_store: RunStateStore | None = None
    cwd: str = ""
    run_id: str = ""
    _seen: set[str] = field(default_factory=set)
    _write_keys: set[str] = field(default_factory=set)
    _persisted_finish: bool = False

    def __post_init__(self) -> None:
        if self.state_store is not None:
            self._ensure_run_started()

    def _ensure_run_started(self) -> None:
        if self.state_store is None or self.run_id:
            return
        try:
            mode_name = getattr(self.mode, "name", None) or "Balanced"
            self.run_id = self.state_store.start_run(
                self.objective,
                mode_name=str(mode_name),
                max_steps=self.max_steps,
                cwd=self.cwd,
            )
        except Exception:
            pass

    def _persist_finish(self, status: str) -> None:
        if self._persisted_finish or self.state_store is None or not self.run_id:
            return
        self._persisted_finish = True
        try:
            self.state_store.finish_run(
                self.run_id,
                status=status,
                taint_level=int(self.taint.level),
                taint_summary=self.taint.summary,
            )
        except Exception:
            pass

    def sync_planner_taint(self) -> None:
        """Merge any taint events recorded during planner workspace inspection."""
        planner_taint = getattr(self.planner, "taint", None)
        if isinstance(planner_taint, TaintTracker) and planner_taint.is_tainted:
            for ev in planner_taint.events:
                if ev not in self.taint.events:
                    self.taint.mark(ev.level, ev.source, ev.detail, ev.markers)

    def accept(self, action: AgentAction) -> AgentAction:
        self.sync_planner_taint()
        if self.stopped:
            return AgentAction("respond", "This task has been stopped.")
        if action.action == "respond":
            self.stopped = True
            self.pending = None
            outcome = action.outcome or (
                "completed" if self.planner is None and self.observations and self.observations[-1]["success"]
                else "incomplete"
            )
            self._persist_finish(outcome)
            return replace(action, outcome=outcome)
        signature = repr(
            (
                action.action,
                action.command,
                action.paths,
                [(f.path, f.content) for f in action.files],
                action.tool,
                action.tool_args,
            )
        )
        key = hashlib.sha256(signature.encode()).hexdigest()
        if self.steps >= self.max_steps or key in self._seen:
            self.stopped = True
            self._persist_finish("paused_limit")
            return AgentAction(
                "respond",
                "I paused because this task reached its step limit or repeated an action. "
                "Review the results before starting another attempt.",
            )
        self._seen.add(key)
        if action.action == "code_write":
            self._write_keys.add(key)
        self.steps += 1
        self.pending = action
        if self.state_store is not None:
            self._ensure_run_started()
            if self.run_id:
                try:
                    files_list = [f.path for f in action.files] or list(action.paths)
                    self.state_store.record_step_planned(
                        self.run_id,
                        step_index=self.steps,
                        action_type=action.action,
                        command=action.command,
                        tool_name=action.tool,
                        files=files_list,
                        message=action.message,
                        taint_level=int(self.taint.level),
                        taint_summary=self.taint.summary,
                    )
                except Exception:
                    pass
        return action

    def observe(self, result) -> bool:
        if self.stopped or self.pending is None:
            return False
        action, self.pending = self.pending, None
        if action.action == "code_write" and getattr(result, "success", False):
            # File state changed on disk: allow re-running verification commands (e.g. pytest)
            # while still preventing identical repeated writes.
            self._seen = set(self._write_keys)
        obs_limit = (
            32_000
            if (self.mode is not None and getattr(self.mode, "prompt_tokens", 0) >= 64_000)
            else 6000
        )
        output_text = str(result.output)[-obs_limit:]
        cmd_or_tool = action.command or f"{action.tool} {action.tool_args}".strip()
        self.taint.observe_action_output(action.action, cmd_or_tool, output_text)
        planner_taint = getattr(self.planner, "taint", None)
        if isinstance(planner_taint, TaintTracker) and self.taint.is_tainted:
            for ev in self.taint.events:
                if ev not in planner_taint.events:
                    planner_taint.mark(ev.level, ev.source, ev.detail, ev.markers)
        self.observations.append(
            {
                "action": action.action,
                "command": action.command,
                "paths": [f.path for f in action.files],
                "success": bool(result.success),
                "exit_code": getattr(result, "exit_code", None),
                "cancelled": bool(getattr(result, "cancelled", False)),
                "output": output_text,
            }
        )
        if self.state_store is not None and self.run_id:
            try:
                self.state_store.record_step_observed(
                    self.run_id,
                    step_index=self.steps,
                    success=bool(result.success),
                    output_excerpt=output_text,
                    taint_level=int(self.taint.level),
                    taint_summary=self.taint.summary,
                )
            except Exception:
                pass
        return True

    def stop(self, status: str = "") -> None:
        self.stopped = True
        self.pending = None
        self._persist_finish(status or "stopped")


@dataclass
class AgentLoop:
    """Runs a multi-step task: plan -> execute -> observe -> plan the next step.

    The loop ends when: the planner answers (respond), an action has
    continue_after_result=False, the step limit is reached, an action repeats,
    the user cancels, or an action was not executed (e.g. approval declined).
    """

    objective: str
    planner: object
    on_action: Callable
    on_progress: Callable | None = None
    cancelled: Callable | None = None
    max_steps: int = 8
    observations: list[dict] = field(default_factory=list)
    max_retries: int = 3
    steps: int = 0
    finished: bool = False
    _seen: set[str] = field(default_factory=set)

    def _finish(self, message: str) -> str:
        self.finished = True
        return message

    def run(self, first_action: AgentAction | None = None) -> str:
        from ai.runtime.recovery import RecoveryState

        recovery = RecoveryState(self.max_retries)
        write_keys: set[str] = set()
        action = first_action if first_action is not None else self.planner.plan(self.objective)
        while not self.finished:
            if self.cancelled and self.cancelled():
                return self._finish("Task was cancelled.")
            if action.action == "respond":
                return self._finish(action.message)

            signature = repr(
                (
                    action.action,
                    action.command,
                    action.paths,
                    [(f.path, f.content) for f in action.files],
                    action.tool,
                    action.tool_args,
                )
            )
            key = hashlib.sha256(signature.encode()).hexdigest()
            if key in self._seen:
                return self._finish(
                    "Task paused: the same action came up twice. Review the results before continuing."
                )
            if self.steps >= self.max_steps:
                return self._finish(
                    f"Task paused after {self.max_steps} steps. Review the results and continue if needed."
                )
            self._seen.add(key)
            if action.action == "code_write":
                write_keys.add(key)
            self.steps += 1
            if self.on_progress:
                self.on_progress(
                    f"Step {self.steps}: {action.message or action.command or action.action}"
                )

            try:
                result = self.on_action(action)
            except Exception as exc:  # keep the loop from crashing the UI thread
                return self._finish(f"Task stopped: step {self.steps} failed ({exc}).")
            if result is None:
                return self._finish(f"Task stopped: step {self.steps} was not executed.")

            self.observations.append(
                {
                    "step": self.steps,
                    "action": action.action,
                    "command": action.command,
                    "paths": [f.path for f in action.files],
                    "success": bool(result.success),
                    "exit_code": getattr(result, "exit_code", None),
                    "output": str(result.output)[-3000:],
                }
            )
            if not result.success:
                recovery.fail(action.command or action.action, str(result.output))
                if recovery.exhausted:
                    return self._finish("Task paused: automatic repair limit reached.\n" + str(result.output))
            elif action.action == "code_write":
                self._seen = set(write_keys)
            if not getattr(action, "continue_after_result", False):
                return self._finish(
                    f"Done. {action.message}".strip() if result.success
                    else f"Task failed. {result.output}"
                )
            action = self.planner.continue_task(self.objective, self.observations)
        return "Task completed."
