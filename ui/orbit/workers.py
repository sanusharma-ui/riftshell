"""ui/orbit/workers.py - Background QThread workers for Orbit planning, tools, and file writes."""
from __future__ import annotations

from dataclasses import replace
from time import perf_counter

from PySide6.QtCore import QThread, Signal

from ai.code_writer import WriteResult, apply_file_writes, preview_file_writes
from ai.desktop_settings import load_desktop_config, resolve_active_workspace_root
from ai.provider_runtime import PROVIDER_RUNTIME
from core.base import CommandResult
from core.shell import Shell
from ui.widgets import _mw_attr


class OrbitWorker(QThread):
    planned = Signal(object)
    failed = Signal(str)
    progress = Signal(str)
    activity = Signal(str, str)

    def __init__(self, shell: Shell, prompt: str, parent=None, task=None, execute: bool = False, planner=None):
        super().__init__(parent)
        self.shell = shell
        self.prompt = prompt
        self.task = task
        self.execute = execute
        self.planner = planner

    def _run_safe_shell(self, cmd: str) -> tuple[bool, str]:
        res = self.shell.execute_line(cmd)
        return bool(getattr(res, "success", False)), str(getattr(res, "output", "") or "")

    def run(self):
        started = perf_counter()
        try:
            from ai.llm import AgentPlanner

            config_loader = _mw_attr("load_desktop_config", load_desktop_config)
            planner = self.planner or (self.task.planner if self.task else None)
            if planner is None:
                config = self.task.planner.config if self.task and self.task.planner else config_loader()
                if self.task and self.task.mode and not self.task.planner:
                    config = replace(config, orbit_mode=self.task.mode)
                planner = AgentPlanner(
                    config=config,
                    command_names=self.shell.registry.all_names(),
                    command_catalog=self.shell.registry.catalog_entries(),
                    command_metadata=self.shell.registry.list_metadata(),
                    current_dir_provider=lambda: self.shell.ctx.cwd,
                    last_output_provider=lambda: self.shell.ctx.last_output,
                    cancelled=lambda task=self.task: bool(task and task.stopped),
                    native_context_provider=getattr(self.shell, "native_context_provider", None),
                )
            if self.task:
                if not self.task.planner:
                    self.task.max_steps = planner.mode.max_steps
                self.task.planner = planner
            planner.progress = self.progress.emit
            planner.activity_callback = self.activity.emit
            if isinstance(self.shell, Shell):
                planner.safe_shell_runner = self._run_safe_shell
            action = (
                planner.continue_task(self.prompt, self.task.observations)
                if self.task and self.task.observations
                else planner.plan(self.prompt, execute=self.execute)
            )
            self.planned.emit(action)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            PROVIDER_RUNTIME.record(
                "planning",
                elapsed_seconds=perf_counter() - started,
                continuation=bool(self.task and self.task.observations),
            )


class ProjectAgentWorker(QThread):
    """Runs the project agent (explore -> roadmap, or implement an approved roadmap) off the UI thread."""

    event = Signal(str, str)          # (kind, text) live activity
    roadmap_ready = Signal(object)    # Roadmap awaiting approval
    answer_ready = Signal(str)        # analysis answer (markdown)
    report_ready = Signal(object)     # AgentReport after implementation
    failed = Signal(str)

    def __init__(self, planner, *, root, current_dir, task: str, kind: str, roadmap_path: str = "",
                 allow_outside_workspace: bool = False, parent=None):
        super().__init__(parent)
        self.planner = planner
        self.root = root
        self.current_dir = current_dir
        self.task_text = task
        self.kind = kind  # "change" | "analyze" | "implement"
        self.roadmap_path = roadmap_path
        self.allow_outside_workspace = allow_outside_workspace
        self.stopped = False

    def stop(self):
        self.stopped = True

    def run(self):
        from ai.project_agent import AgentCancelled, ProjectAgent
        from ai.runtime.process import process_context

        started = perf_counter()
        is_hybrid = self.kind in {"hybrid", "hybrid_build"}
        agent = ProjectAgent(
            self.planner,
            root=self.root,
            current_dir=self.current_dir,
            emit=self.event.emit,
            cancelled=lambda: self.stopped,
            allow_outside_workspace=self.allow_outside_workspace,
            hybrid=is_hybrid,
        )
        try:
            with process_context(lambda: self.stopped, self.event.emit):
                if self.kind == "implement":
                    self.report_ready.emit(agent.implement(self.roadmap_path))
                elif self.kind in {"build", "hybrid_build"}:
                    self.report_ready.emit(agent.build(self.task_text))
                elif self.kind in {"change", "hybrid"}:
                    self.roadmap_ready.emit(agent.build_roadmap(self.task_text))
                else:
                    self.answer_ready.emit(agent.answer(self.task_text))
        except AgentCancelled:
            self.failed.emit("Stopped.")
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            PROVIDER_RUNTIME.record("project_agent", kind=self.kind, elapsed_seconds=perf_counter() - started)


class ToolWorker(QThread):
    result_ready = Signal(object)
    failed = Signal(str)

    def __init__(self, bridge, action, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.action = action

    def run(self):
        try:
            act = self.action.action
            if act == "screenshot":
                from ai.screenshot import capture_screenshot
                path = capture_screenshot()
                self.result_ready.emit(CommandResult(output=f"Screenshot saved to {path}", success=True))
                return

            tool = getattr(self.action, "tool", "") or act
            tool_args = getattr(self.action, "tool_args", {}) or {}

            if tool == "run_command":
                name = tool_args.get("name", "")
                args = tool_args.get("args", [])
                res = self.bridge.run_command(name, args)
                self.result_ready.emit(res)
            elif tool == "browser" or act == "browser":
                op = tool_args.get("operation") or (
                    self.action.command.split()[0] if self.action.command else "snapshot"
                )
                res = self.bridge.browser(op, **tool_args)
                self.result_ready.emit(CommandResult(output=str(res), success=True))
            elif tool == "pc":
                op = tool_args.get("operation", "windows")
                res = self.bridge.pc(op, **tool_args)
                self.result_ready.emit(CommandResult(output=str(res), success=True))
            elif tool == "start_background":
                import json
                from ai.runtime.task_manager import get_background_task_manager

                mgr = get_background_task_manager()
                summary = mgr.start_task(
                    str(tool_args.get("command", "")),
                    cwd=tool_args.get("cwd") or self.bridge.shell.ctx.cwd,
                    workspace_root=tool_args.get("workspace_root") or self.bridge.shell.ctx.cwd,
                    allow_outside_workspace=bool(tool_args.get("allow_outside_workspace", False)),
                    label=str(tool_args.get("label", "") or ""),
                )
                self.result_ready.emit(CommandResult(output=json.dumps(summary, indent=2), success=True))
            elif tool == "stop_task":
                from ai.runtime.task_manager import get_background_task_manager

                mgr = get_background_task_manager()
                ok, msg = mgr.stop_task(str(tool_args.get("task_id", "")))
                self.result_ready.emit(CommandResult(output=msg, success=ok))
            else:
                self.result_ready.emit(CommandResult(output=f"Unknown tool: {tool}", success=False))
        except Exception as exc:
            self.failed.emit(str(exc))


class FileWriteWorker(QThread):
    result_ready = Signal(object)

    def __init__(
        self,
        files,
        workspace_root,
        allow_outside_workspace,
        current_dir,
        expected_snapshots=None,
        parent=None,
        *,
        run_id: str = "",
    ):
        super().__init__(parent)
        self.files = files
        self.workspace_root = workspace_root
        self.allow_outside_workspace = allow_outside_workspace
        self.current_dir = current_dir
        self.expected_snapshots = expected_snapshots
        self.run_id = run_id

    def run(self):
        try:
            result = apply_file_writes(
                self.files,
                self.workspace_root,
                self.allow_outside_workspace,
                self.current_dir,
                self.expected_snapshots,
                run_id=self.run_id,
            )
        except Exception as exc:
            result = WriteResult(output=f"File update failed: {exc}", success=False)
        self.result_ready.emit(result)


class PreviewWorker(QThread):
    result_ready = Signal(object, object, str)  # (preview, action, message)

    def __init__(self, action, config, current_dir, message, parent=None):
        super().__init__(parent)
        self.action = action
        self.config = config
        self.current_dir = current_dir
        self.message = message

    def run(self):
        try:
            active_root = resolve_active_workspace_root(self.config.workspace_root, self.current_dir)
            preview = preview_file_writes(
                self.action.files,
                active_root,
                self.config.allow_outside_workspace,
                self.current_dir,
            )
        except Exception as exc:
            preview = WriteResult(output=f"Preview failed: {exc}", success=False)
        self.result_ready.emit(preview, self.action, self.message)
