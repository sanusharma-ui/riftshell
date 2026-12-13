"""ui/orbit/panel.py - Output-only Orbit AI Copilot panel.

Receives prompts routed from the unified terminal input bar via `@orbit` / `@o`
and displays Orbit's reasoning, analysis, diffs, and step status without a
duplicate input bar.
"""
from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from time import perf_counter

from PySide6.QtCore import QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QTextCursor, QTextOption
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ai.agent_run import AgentRun
from ai.desktop_settings import (
    load_desktop_config,
    load_mode_preferences,
    resolve_active_workspace_root,
)
from ai.project_agent import classify_task, strip_task_prefix
from ai.provider_runtime import PROVIDER_RUNTIME
from ai.safety import SafetyPolicy
from ui.input_router import pending_action_reply
from ui.orbit.workers import OrbitWorker, PreviewWorker, ProjectAgentWorker
from ui.widgets import _mw_attr, _paint_hud_brackets, animate_dialog_flip_open

_ACTIVITY_ICONS = {
    "phase": "◆", "read": "›", "search": "⌕", "think": "◈", "note": "•", "plan": "▦",
    "step": "▶", "patch": "⚡", "diff": "⚡", "write": "▪", "ok": "✓", "warn": "△", "error": "✕", "time": "◷",
}


def _temp_monitor():
    """Optional temporary diagnostic monitor hook (safe to delete `temp_monitor/` anytime)."""
    try:
        import temp_monitor

        return temp_monitor
    except ImportError:
        return None


class OrbitPanel(QFrame):
    action_requested = Signal(object, bool, object)
    output_ready = Signal(object, str)
    activity_posted = Signal(object, str, str)  # (session, kind, text)
    stream_status = Signal(str)
    collapse_requested = Signal()
    approval_state_changed = Signal(bool, str, str)  # (active, headline, detail)

    def __init__(self, session_provider, parent=None):
        super().__init__(parent)
        self.setObjectName("inspector")
        self.session_provider = session_provider
        self.safety = SafetyPolicy()
        self.planner = None
        self.worker: OrbitWorker | None = None
        self.pending_action = None
        self.pending_snapshots = None
        self.task = None
        self.task_session = None
        self.task_cwd = None
        self.executing = False
        self._thinking = False
        self.continue_timer = QTimer(self)
        self.continue_timer.setSingleShot(True)
        self.continue_timer.timeout.connect(self._continue_task)
        # Project agent (explore -> roadmap -> approve -> patch) state
        self._agent_worker: ProjectAgentWorker | None = None
        self.pending_roadmap = None
        self._agent_root = None
        self._activity_index: int | None = None
        self._activity_lines: list[str] = []
        self._activity_rendered_count = 0
        self._activity_header = ""
        self._activity_timer = QTimer(self)
        self._activity_timer.setSingleShot(True)
        self._activity_timer.timeout.connect(self._flush_activity)

        heading = QLabel("◈  ORBIT AI COPILOT")
        heading.setObjectName("sectionTitle")
        hf = heading.font()
        hf.setLetterSpacing(QFont.PercentageSpacing, 108)
        heading.setFont(hf)

        self.thinking_indicator = QLabel("IDLE")
        self.thinking_indicator.setObjectName("statusPill")
        self.thinking_timer = QTimer(self)
        self.thinking_timer.timeout.connect(self._advance_thinking_indicator)
        self.thinking_frame = 0

        self.collapse_btn = QPushButton("»")
        self.collapse_btn.setObjectName("railToggleBtn")
        self.collapse_btn.setFixedSize(42, 36)
        self.collapse_btn.setToolTip("Collapse Orbit Panel")
        self.collapse_btn.setCursor(Qt.PointingHandCursor)
        self.collapse_btn.clicked.connect(self.collapse_requested.emit)

        self.stream_timer = QTimer(self)
        self.stream_timer.timeout.connect(self._stream_next_chunk)
        self.stream_text = ""
        self.stream_index = 0
        self.stream_message_index: int | None = None
        self.stream_done = None
        self._preview_worker = None
        self.messages: list[tuple[str, str]] = []
        self._last_rendered_count = 0

        self.status = QLabel("Type @orbit <question> in the command bar to ask Orbit.")
        self.status.setObjectName("orbitStatusBanner")
        self.status.setWordWrap(True)

        self.conversation = QTextEdit()
        self.conversation.setObjectName("orbitConversation")
        self.conversation.setReadOnly(True)
        self.conversation.setMinimumHeight(240)
        self.conversation.setPlaceholderText(
            "Orbit output appears here.\n\n"
            "Try in the main input bar:\n"
            "  @orbit explain this project\n"
            "  @orbit check git status\n"
            "  @o list largest files"
        )
        self.conversation.setLineWrapMode(QTextEdit.WidgetWidth)
        self.conversation.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.conversation.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.conversation.document().setDocumentMargin(8)
        self.conversation.document().setDefaultStyleSheet("""
            body, p, div, span {
                white-space: pre-wrap;
                overflow-wrap: anywhere;
                word-break: break-word;
                line-height: 145%;
                min-width: 0;
            }
            pre, code {
                white-space: pre-wrap;
                overflow-wrap: anywhere;
                word-break: break-all;
                font-family: "Cascadia Code", "JetBrains Mono", monospace;
                font-size: 12.5px;
                line-height: 142%;
            }
            a {
                color: #C084FC;
                overflow-wrap: anywhere;
                word-break: break-all;
            }
        """)

        self.approve_button = QPushButton("✓  Approve & run")
        self.approve_button.setObjectName("approveButton")
        self.approve_button.setEnabled(False)
        self.reject_button = QPushButton("✕  Dismiss")
        self.reject_button.setObjectName("dismissButton")
        self.reject_button.setEnabled(False)
        self.stop_button = QPushButton("■  Stop")
        self.stop_button.setObjectName("stopButton")
        self.stop_button.setEnabled(False)

        self.review_row = QWidget()
        review_layout = QHBoxLayout(self.review_row)
        review_layout.setContentsMargins(0, 0, 0, 0)
        review_layout.setSpacing(6)
        review_layout.addWidget(self.approve_button, 1)
        review_layout.addWidget(self.reject_button, 1)
        self.review_row.setVisible(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        header = QHBoxLayout()
        header.addWidget(heading)
        header.addStretch()
        header.addWidget(self.thinking_indicator)
        header.addWidget(self.collapse_btn)
        layout.addLayout(header)

        mode_card = QFrame()
        mode_card.setObjectName("modeBar")
        mode_row = QHBoxLayout(mode_card)
        mode_row.setContentsMargins(10, 6, 10, 6)
        mode_row.setSpacing(8)
        self.mode_selector = QComboBox()
        self.mode_selector.setToolTip("Choose the budget for your next Orbit task")
        self.mode_selector.currentIndexChanged.connect(self._select_mode)
        mode_button = QPushButton("Modes…")
        mode_button.clicked.connect(self._edit_modes)
        mode_lbl = QLabel("MODE")
        mode_lbl.setObjectName("eyebrow")
        mode_row.addWidget(mode_lbl)
        mode_row.addWidget(self.mode_selector, 1)
        mode_row.addWidget(mode_button)
        layout.addWidget(mode_card)

        self._reload_modes()
        layout.addWidget(self.status)
        layout.addWidget(self.conversation, 1)
        layout.addWidget(self.review_row)

        footer = QFrame()
        footer.setObjectName("orbitFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 7, 10, 7)
        footer_layout.setSpacing(8)
        self.footer_hint = QLabel("◈  Prefix @orbit or @o in command bar")
        self.footer_hint.setObjectName("sessionPath")
        self.footer_hint.setWordWrap(True)
        footer_layout.addWidget(self.footer_hint, 1)
        footer_layout.addWidget(self.stop_button)
        layout.addWidget(footer)

        self.approve_button.clicked.connect(self.approve)
        self.reject_button.clicked.connect(self.reject_pending)
        self.stop_button.clicked.connect(self.stop_task)

    @property
    def can_accept_input(self) -> bool:
        """True when Orbit is idle and ready to accept a new `@orbit` prompt."""
        return (
            not self._thinking
            and not self.executing
            and not self.continue_timer.isActive()
            and self._preview_worker is None
            and not (self.worker is not None and self.worker.isRunning())
            and not (self._agent_worker is not None and self._agent_worker.isRunning())
        )

    def paintEvent(self, event):
        super().paintEvent(event)
        _paint_hud_brackets(self)

    def _set_pending_approval(self, active: bool, headline: str = "", detail: str = ""):
        self.approve_button.setEnabled(active)
        self.reject_button.setEnabled(active)
        self.review_row.setVisible(active)
        self.approval_state_changed.emit(active, headline, detail)

    def _reload_modes(self):
        self.mode_selector.blockSignals(True)
        self.mode_selector.clear()
        try:
            modes, selected = load_mode_preferences()
            for mode in modes:
                self.mode_selector.addItem(mode.name, mode.name)
                self.mode_selector.setItemData(
                    self.mode_selector.count() - 1,
                    f"~{mode.prompt_tokens} prompt tokens; {mode.output_tokens} output tokens; "
                    f"{mode.max_files} files; {mode.max_steps} planning decisions",
                    Qt.ToolTipRole,
                )
            self.mode_selector.setCurrentIndex(self.mode_selector.findData(selected.name))
        except ValueError as exc:
            self.status.setText(str(exc))
        finally:
            self.mode_selector.blockSignals(False)

    def _select_mode(self, index):
        if index >= 0:
            settings = QSettings("RiftShell", "RiftShell")
            settings.setValue("ai/mode", self.mode_selector.itemData(index))
            settings.sync()

    def _edit_modes(self):
        from ui.orbit_modes import OrbitModesDialog
        try:
            dialog = OrbitModesDialog(self)
            animate_dialog_flip_open(dialog, self.window() if self.window() else self)
            if dialog.exec() == QDialog.Accepted:
                self._reload_modes()
        except ValueError as exc:
            QMessageBox.warning(self, "Orbit modes", str(exc))

    def _set_thinking(self, thinking: bool):
        was_ready = self.can_accept_input
        if thinking:
            self._thinking = True
            self.thinking_frame = 0
            self.thinking_indicator.setText("THINKING  |")
            self.thinking_timer.start(110)
            return
        self._thinking = False
        self.thinking_timer.stop()
        self.thinking_indicator.setText("IDLE")
        if not was_ready and self.can_accept_input:
            PROVIDER_RUNTIME.record("input_ready")

    def _advance_thinking_indicator(self):
        frames = ("|", "/", "-", "\\")
        self.thinking_indicator.setText(f"THINKING  {frames[self.thinking_frame % len(frames)]}")
        self.thinking_frame += 1

    def _active_session(self, fallback=None):
        return self.task_session or self.session_provider() or fallback

    def _active_native_context(self, fallback=None) -> str:
        sess = self._active_session(fallback)
        if sess is None:
            return ""
        provider = getattr(sess.shell, "native_context_provider", None)
        if callable(provider):
            return provider()
        native = getattr(sess, "native", None)
        if native is not None and callable(getattr(native, "context_summary", None)):
            return native.context_summary()
        return ""

    def _ensure_planner(self, session):
        config_loader = _mw_attr("load_desktop_config", load_desktop_config)
        if self.planner is None:
            from ai.llm import AgentPlanner
            try:
                _, mode = load_mode_preferences()
            except Exception:
                mode = None
            config = config_loader()
            if mode:
                config = replace(config, orbit_mode=mode)
            self.planner = AgentPlanner(
                config=config,
                command_names=session.shell.registry.all_names(),
                command_catalog=session.shell.registry.catalog_entries(),
                command_metadata=session.shell.registry.list_metadata(),
                current_dir_provider=lambda fallback=session: self._active_session(fallback).shell.ctx.cwd,
                last_output_provider=lambda fallback=session: self._active_session(fallback).shell.ctx.last_output,
                cancelled=lambda: bool(self.task and self.task.stopped),
                native_context_provider=(
                    (lambda fallback=session: self._active_native_context(fallback))
                    if (
                        getattr(session.shell, "native_context_provider", None) is not None
                        or getattr(session, "native", None) is not None
                    )
                    else None
                ),
            )
        else:
            try:
                _, mode = load_mode_preferences()
                if mode:
                    self.planner.mode = mode
            except Exception:
                pass
        return self.planner

    def submit_prompt(self, prompt: str, session=None) -> bool:
        """Accept a prompt routed from the unified command bar (`@orbit <prompt>`)."""
        prompt = prompt.strip()
        session = session or self.session_provider()
        if not prompt or session is None:
            return False
        if not self.can_accept_input:
            self.status.setText("Orbit is busy with the current step. Wait a moment or click Stop.")
            return False

        if self.pending_roadmap is not None:
            decision = pending_action_reply(prompt)
            if decision in {"approve", "reject"}:
                self._append("You", prompt)
                self.approve() if decision == "approve" else self.reject_pending()
                return True
            followup_kind = classify_task(prompt)
            if followup_kind in {"change", "build", "hybrid", "hybrid_build"}:
                from ai.project_agent import ProjectAgent

                prev_roadmap = self.pending_roadmap
                self.pending_roadmap = None
                self.approve_button.setText("✓  Approve & run")
                self._set_pending_approval(False)
                self._append("You", prompt)
                planner = self._ensure_planner(session)
                refined_task = ProjectAgent.format_refinement_task(
                    prev_roadmap, strip_task_prefix(prompt)
                )
                if getattr(prev_roadmap, "hybrid", False) and followup_kind == "change":
                    followup_kind = "hybrid"
                elif getattr(prev_roadmap, "hybrid", False) and followup_kind == "build":
                    followup_kind = "hybrid_build"
                self._start_project_agent(session, planner, refined_task, followup_kind)
                return True

        if self.pending_action:
            decision = pending_action_reply(prompt)
            if decision == "approve":
                self._append("You", prompt)
                self.approve()
                return True
            if decision == "reject":
                self._append("You", prompt)
                self.reject_pending()
                return True

        planner = self._ensure_planner(session)
        objective = planner.confirm_pending(prompt)
        is_execute = objective is not None
        task_objective = objective if is_execute else prompt

        try:
            _, mode = load_mode_preferences()
        except ValueError as exc:
            self._append("Orbit", str(exc))
            return False
        self._append("You", prompt)
        self.dismiss()
        state_store = None
        try:
            from ai.runtime.state_store import RunStateStore

            raw_ws = getattr(getattr(planner, "config", None), "workspace_root", None) or session.shell.ctx.cwd
            resolved_ws = resolve_active_workspace_root(raw_ws, session.shell.ctx.cwd)
            if not (os.environ.get("PYTEST_CURRENT_TEST") and resolved_ws == Path.cwd().resolve(strict=False)):
                state_store = RunStateStore(resolved_ws)
        except Exception:
            state_store = None
        self.task = AgentRun(
            task_objective,
            max_steps=mode.max_steps,
            mode=mode,
            planner=planner,
            state_store=state_store,
            cwd=str(session.shell.ctx.cwd),
        )
        self.task_session = session
        self.task_cwd = session.shell.ctx.cwd
        self.stop_button.setEnabled(True)
        mon = _temp_monitor()
        if mon is not None:
            try:
                cfg = getattr(planner, "config", None)
                raw_ws = getattr(cfg, "workspace_root", None) or session.shell.ctx.cwd
                ws_root = resolve_active_workspace_root(raw_ws, session.shell.ctx.cwd)
                mon.start_run(
                    task_objective,
                    run_id=getattr(self.task, "run_id", None) or None,
                    source="orbit",
                    cwd=str(session.shell.ctx.cwd),
                    workspace_root=str(ws_root),
                    orbit_mode=getattr(mode, "name", ""),
                    provider_order=list(getattr(cfg, "ai_provider_order", ()) or ()),
                )
            except Exception:
                pass
        self.activity_posted.emit(session, "start", f"Orbit: {task_objective[:110]}")
        self._start_planning(execute=is_execute)
        return True

    # ------------------------------------------------------------------ project agent
    def _start_project_agent(self, session, planner, task: str, kind: str, roadmap=None):
        config = getattr(planner, "config", None)
        raw_ws = getattr(config, "workspace_root", None) or session.shell.ctx.cwd
        try:
            root = planner.effective_workspace_root(session.shell.ctx.cwd)
        except Exception:
            root = resolve_active_workspace_root(raw_ws, session.shell.ctx.cwd)
        self._agent_root = root
        self.task_session = session
        self.task_cwd = session.shell.ctx.cwd
        if kind in {"change", "build", "hybrid", "hybrid_build", "analyze"}:
            memory = getattr(planner, "memory", None)
            if memory is not None:
                try:
                    memory.add("user", task[:1500], cwd=root)
                except Exception:
                    pass
        headline = {
            "change": "Working on your project task",
            "build": "Building & verifying your project task",
            "hybrid": "Architecting roadmap (Hybrid Cloud + Local)",
            "hybrid_build": "Building & verifying (Hybrid Cloud Architect + Local Builder)",
            "analyze": "Reading your project",
            "implement": "Implementing the approved roadmap",
        }[kind]
        self._begin_activity(f"**{headline}** · `{root}`")
        self.activity_posted.emit(session, "start", f"{headline} ({root})")
        self.status.setText(f"{headline}…")
        self._set_pending_approval(False)
        self._set_thinking(True)
        self.stop_button.setEnabled(True)
        worker = ProjectAgentWorker(
            planner,
            root=root,
            current_dir=session.shell.ctx.cwd,
            task=task,
            kind=kind,
            roadmap_path=getattr(roadmap, "json_path", "") if roadmap else "",
            allow_outside_workspace=bool(getattr(config, "allow_outside_workspace", False)),
            parent=self,
        )
        worker.event.connect(self._on_agent_event)
        worker.roadmap_ready.connect(self._on_roadmap_ready)
        worker.answer_ready.connect(self._on_agent_answer)
        worker.report_ready.connect(self._on_agent_report)
        worker.failed.connect(self._on_agent_failed)
        worker.finished.connect(lambda w=worker: self._agent_finished(w))
        self._agent_worker = worker
        worker.start()

    def _begin_activity(self, header: str):
        self._finish_stream()
        self._activity_header = header
        self._activity_lines = []
        self._activity_rendered_count = 0
        self.messages.append(("Orbit", header))
        self._activity_index = len(self.messages) - 1
        self._render_conversation()

    def _on_agent_event(self, kind: str, text: str):
        if self.sender() is not self._agent_worker:
            return
        session = self.task_session or self.session_provider()
        if kind == "stream":
            plain = text.replace("`", "")
            self.status.setText(plain[:180])
            self.footer_hint.setText(plain[:70])
            self.stream_status.emit(plain[:140])
            if session is not None:
                self.activity_posted.emit(session, "stream", plain[:140])
            return
        icon = _ACTIVITY_ICONS.get(kind, "·")
        if kind == "diff":
            try:
                payload = json.loads(text)
                rel = str(payload.get("path") or "file")
                added = int(payload.get("added") or 0)
                removed = int(payload.get("removed") or 0)
                summary = f"Diff: {rel} (+{added} −{removed})"
            except (TypeError, ValueError):
                summary = "Diff updated"
            line = f"{icon} {summary}"
            self._activity_lines.append(line)
            self.status.setText(line[:180])
            self.footer_hint.setText(line[:70])
            self.stream_status.emit(line[:140])
            if session is not None:
                self.activity_posted.emit(session, "diff", text)
            if not self._activity_timer.isActive():
                self._activity_timer.start(100)
            return
        label_map = {
            "phase": "**◆ Stage:**",
            "step": "**▶ Step:**",
            "read": "› **Reading:**",
            "search": "⌕ **Inspecting:**",
            "think": "◈ **Thinking:**",
            "note": "• **Note:**",
            "plan": "▦ **Roadmap:**",
            "patch": "⚡ **Patch:**",
            "write": "✓ **Saved:**",
            "ok": "✓ **Verified:**",
            "warn": "△ **Notice:**",
            "error": "✕ **Issue:**",
            "time": "◷",
        }
        prefix = label_map.get(kind, icon)
        line = f"{prefix} {text}"
        self._activity_lines.append(line)
        if kind != "time":
            plain = f"{icon} {text}".replace("`", "")
            self.status.setText(plain[:180])
            self.footer_hint.setText(plain[:70])
            self.stream_status.emit(plain[:140])
        if session is not None and kind != "time":
            self.activity_posted.emit(session, kind, f"{icon} {text}")
            mon = _temp_monitor()
            if mon is not None:
                cat_map = {
                    "phase": "decision", "step": "decision", "plan": "decision",
                    "read": "tool", "search": "tool", "think": "thinking",
                    "patch": "file", "write": "file", "error": "error", "warn": "error",
                }
                st_map = {"ok": "ok", "write": "ok", "warn": "warn", "error": "error"}
                try:
                    mon.record_event(
                        category=cat_map.get(kind, "decision"),
                        kind=kind,
                        title=text.replace("`", "").strip()[:160],
                        status=st_map.get(kind, "info"),
                        phase=kind.title(),
                        details={"source": "project_agent", "raw_text": text},
                    )
                except Exception:
                    pass
        if not self._activity_timer.isActive():
            self._activity_timer.start(100)

    def _flush_activity(self):
        if self._activity_index is None or self._activity_index >= len(self.messages):
            return
        lines = self._activity_lines
        if len(lines) == self._activity_rendered_count:
            return
        self._activity_rendered_count = len(lines)
        hidden = max(0, len(lines) - 45)
        visible = lines[hidden:]
        body = "\n\n".join(([f"_… {hidden} earlier events_"] if hidden else []) + visible)
        self.messages[self._activity_index] = ("Orbit", f"{self._activity_header}\n\n{body}")
        self._last_rendered_count = 0
        self._render_conversation()

    def _end_activity(self):
        self._activity_timer.stop()
        self._flush_activity()
        self._activity_index = None
        self.footer_hint.setText("◈  Prefix @orbit or @o in command bar")

    def _agent_finished(self, worker):
        if self._agent_worker is worker:
            self._agent_worker = None
            self._set_thinking(False)
            if self.pending_roadmap is None:
                self.stop_button.setEnabled(False)
        worker.deleteLater()

    def _on_roadmap_ready(self, roadmap):
        if self.sender() is not self._agent_worker:
            return
        self._end_activity()
        if session := (self.task_session or self.session_provider()):
            self.activity_posted.emit(
                session,
                "plan_ready",
                f"Roadmap ready: {roadmap.title} ({len(roadmap.steps)} steps)",
            )
        self.pending_roadmap = roadmap
        self._stream(
            "Orbit",
            f"{roadmap.to_markdown()}\n---\nSaved: `{roadmap.md_path}`\n\n"
            "Approve to implement this roadmap step by step (backups are automatic), reply with feedback to "
            "revise the roadmap, or Dismiss to cancel. Tip: prefix `/build ` to build & verify in one pass.",
        )
        self.status.setText("Review the roadmap, then approve to implement it.")
        self.stream_status.emit(self.status.text())
        self.approve_button.setText("✓  Approve roadmap")
        self._set_pending_approval(
            True,
            f"Implement roadmap:  {roadmap.title} ({len(roadmap.steps)} steps)",
            "Patches are applied step by step with automatic backups · /rollback available",
        )

    def _on_agent_answer(self, answer: str):
        if self.sender() is not self._agent_worker:
            return
        self._end_activity()
        if session := (self.task_session or self.session_provider()):
            self.activity_posted.emit(session, "done_run", "Answer ready")
        if mon := _temp_monitor():
            mon.finish_run(status="completed", final_action="respond", final_message=answer)
        if self.task:
            self.task.stop(status="completed")
        self.stop_button.setEnabled(False)
        self._stream("Orbit", answer)
        self.status.setText("Ready for your next @orbit question or task.")
        self.stream_status.emit(self.status.text())
        self._remember_agent_turn(answer)

    def _on_agent_report(self, report):
        if self.sender() is not self._agent_worker:
            return
        self._end_activity()
        if session := (self.task_session or self.session_provider()):
            self.activity_posted.emit(
                session,
                "done_run" if not report.failed_steps else "fail_run",
                "Roadmap implemented." if not report.failed_steps else "Completed with warnings",
            )
        if mon := _temp_monitor():
            mon.finish_run(
                status="completed" if not report.failed_steps else "failed",
                final_action="project_agent",
                final_message=report.text,
            )
        if self.task:
            self.task.stop(status="completed" if not report.failed_steps else "failed")
        self.stop_button.setEnabled(False)
        self._stream("Orbit", report.text)
        self.status.setText(
            "Roadmap implemented." if not report.failed_steps else "Roadmap finished with some problems — see details."
        )
        self.stream_status.emit(self.status.text())
        self._remember_agent_turn(report.text)

    def _on_agent_failed(self, error: str):
        if self.sender() is not self._agent_worker:
            return
        self._end_activity()
        if session := (self.task_session or self.session_provider()):
            self.activity_posted.emit(
                session,
                "fail_run",
                "Stopped." if error == "Stopped." else f"Stopped: {error[:80]}",
            )
        if mon := _temp_monitor():
            mon.finish_run(
                status="stopped" if error == "Stopped." else "failed",
                error="" if error == "Stopped." else error,
                final_message="Stopped." if error == "Stopped." else error,
            )
        if self.task:
            self.task.stop(status="failed" if error != "Stopped." else "stopped")
        self.stop_button.setEnabled(False)
        self._stream("Orbit", f"Task stopped: {error}" if error != "Stopped." else "Stopped. No further changes will be made.")
        self.status.setText("Ready for your next @orbit question or task.")
        self.stream_status.emit(self.status.text())

    def _remember_agent_turn(self, text: str):
        memory = getattr(self.planner, "memory", None)
        if memory is not None:
            try:
                memory.add("assistant", text[:2000])
            except Exception:
                pass

    @staticmethod
    def _uses_explicit_roadmap_pipeline(objective: str, planner: object) -> bool:
        """Route explicit `/plan` / `/build` / `/hybrid` (or custom non-AgentPlanner test doubles) to ProjectAgent;
        all everyday `@orbit` requests run through the single unified native tool loop."""
        low = (objective or "").strip().lower()
        if low.startswith(
            (
                "/plan ",
                "plan: ",
                "/roadmap ",
                "/build ",
                "build: ",
                "/hybrid ",
                "hybrid: ",
                "/hybrid-build ",
                "hybrid-build: ",
                "/code ",
                "/ask ",
            )
        ):
            return True
        if os.getenv("AI_LEGACY_ROADMAP_AGENT", "").strip().lower() in {"1", "true", "yes", "on"}:
            return True
        if planner is not None and not hasattr(planner, "_request_model_action"):
            return True
        return False

    def _start_planning(self, execute: bool = False):
        if not execute and self.task and self.task_session:
            agent_kind = classify_task(self.task.objective)
            if agent_kind is not None:
                planner = self._ensure_planner(self.task_session)
                if self._uses_explicit_roadmap_pipeline(self.task.objective, planner):
                    self._start_project_agent(
                        self.task_session,
                        planner,
                        strip_task_prefix(self.task.objective),
                        agent_kind,
                    )
                    return
        self.status.setText("Thinking with conversation and workspace context…")
        self._set_pending_approval(False)
        self._set_thinking(True)
        self.worker = OrbitWorker(
            self.task_session.shell,
            self.task.objective,
            self,
            task=self.task,
            execute=execute,
            planner=self.planner,
        )
        self.worker.planned.connect(self._show_plan)
        self.worker.failed.connect(self._show_failure)
        self.worker.progress.connect(self._show_provider_progress)
        self.worker.activity.connect(self._on_worker_activity)
        worker = self.worker
        worker.finished.connect(lambda: self._planning_finished(worker))
        self.worker.start()

    def _on_worker_activity(self, kind: str, text: str):
        if self.sender() is not self.worker or not self.task or self.task.stopped:
            return
        icon = _ACTIVITY_ICONS.get(kind, "·")
        plain = f"{icon} {text}".replace("`", "")
        self.status.setText(plain[:180])
        self.stream_status.emit(plain[:140])
        session = self.task_session or self.session_provider()
        if session is not None:
            self.activity_posted.emit(session, kind, f"{icon} {text}")

    def _show_provider_progress(self, message):
        if self.sender() is self.worker and self.task and not self.task.stopped:
            self.status.setText(message)
            self.stream_status.emit(message[:140])

    def _planning_finished(self, worker):
        if self.worker is worker:
            self.worker = None
            self._set_thinking(False)
        worker.deleteLater()

    def _show_plan(self, action):
        if self.sender() is not None and getattr(self.sender(), "task", None) is not self.task:
            return
        if not self.task or self.task.stopped:
            return
        if self.task_session.shell.ctx.cwd != self.task_cwd:
            self.stop_task()
            self._append("Orbit", "The task directory changed while I was planning. Start a fresh request in the intended directory.")
            return
        action = self.task.accept(action)
        if hasattr(self.task, "sync_planner_taint"):
            self.task.sync_planner_taint()
        active_taint = getattr(self.task, "taint", None)
        self.pending_action = None
        self.pending_snapshots = None
        self.approve_button.setText("✓  Approve & run")
        self._set_pending_approval(False)
        message = action.message or (
            "I prepared the following RiftShell command for your review."
            if action.action == "shell"
            else "Here is the result of my workspace analysis."
        )
        step_prefix = (
            f"Step {self.task.steps}: "
            if self.task and (self.task.steps > 1 or getattr(action, "continue_after_result", False))
            else ""
        )
        if action.action == "shell" and action.command:
            decision = self.safety.check_action(action.action, action.command, taint=active_taint)
            if decision.requires_approval:
                self.pending_action = action
                self._stream(
                    "Orbit",
                    f"{step_prefix}{message}\n\nProposed command:\n{action.command}\n\nApproval is required because {decision.reason}",
                )
                self.status.setText("Review the proposed command before approving it.")
                self._set_pending_approval(
                    True,
                    f"Run command:  {action.command}",
                    f"Approval required — {decision.reason}",
                )
                if mon := _temp_monitor():
                    mon.mark_awaiting_approval(
                        action_kind="shell",
                        detail=action.command,
                        reason=decision.reason,
                    )
            else:
                self._stream("Orbit", f"{step_prefix}{message}\n\nRunning in the active terminal:\n{action.command}")
                self.status.setText("Executing in the active terminal. Output will appear there shortly.")
                if mon := _temp_monitor():
                    mon.record_event(
                        category="shell",
                        kind="tool_call",
                        title="Executing shell command in terminal",
                        badge=action.command[:90],
                        status="running",
                        phase="Executing",
                        details={"command": action.command},
                    )
                self.executing = True
                self.action_requested.emit(action, False, None)
        elif action.action in {"tool", "browser", "screenshot"}:
            arg_desc = action.command or f"{action.tool} {action.tool_args}".strip()
            decision = self.safety.check_action(action.action, arg_desc, taint=active_taint)
            tool_label = action.tool or action.action
            if decision.requires_approval:
                self.pending_action = action
                self._stream(
                    "Orbit",
                    f"{step_prefix}{message}\n\nProposed action: `{tool_label}` {action.tool_args or action.command}\n\nApproval is required because {decision.reason}",
                )
                self.status.setText("Review the proposed action before approving it.")
                self.approve_button.setText("✓  Approve & run")
                self._set_pending_approval(
                    True,
                    f"Execute action:  {tool_label} {action.command or ''}".strip(),
                    f"Approval required — {decision.reason}",
                )
            else:
                self._stream("Orbit", f"{step_prefix}{message}\n\nRunning: `{tool_label}`")
                self.status.setText(f"Executing {tool_label}…")
                self.executing = True
                self.action_requested.emit(action, False, None)
        elif action.action == "code_write":
            session = self.task_session
            if session is None:
                self._stream("Orbit", "The active workspace session is no longer available.")
                self.status.setText("Open a workspace session and try again.")
                return
            config_loader = _mw_attr("load_desktop_config", load_desktop_config)
            config = self.task.planner.config if self.task and self.task.planner else config_loader()
            self.status.setText("Generating file preview…")
            self._preview_worker = PreviewWorker(
                action, config, session.shell.ctx.cwd, message, self
            )
            self._preview_worker.result_ready.connect(self._show_preview_result)
            preview_worker = self._preview_worker
            preview_worker.finished.connect(lambda: self._preview_finished(preview_worker))
            self._preview_worker.start()
        else:
            self.task.stop(status=action.outcome or "incomplete")
            self.stop_button.setEnabled(False)
            self._set_thinking(False)
            if action.action != "respond":
                message = "This action is not available in the desktop task runner. No action was executed."
            final_message = (
                f"Task completed: {message}"
                if action.outcome == "completed" and self.task and self.task.steps > 1 and not message.startswith("Task")
                else message
            )
            self._stream("Orbit", final_message)
            self.status.setText("Ready for your next @orbit question or task.")
            finished_snap = None
            if mon := _temp_monitor():
                finished_snap = mon.finish_run(
                    status=("completed" if action.outcome == "completed" else
                            "stopped" if action.outcome in {"stopped", "paused_limit"} else "failed"),
                    final_action=action.action,
                    final_message=final_message,
                )
            if session := (self.task_session or self.session_provider()):
                if finished_snap and finished_snap.get("status") in {"failed", "stopped"}:
                    lbl = "Stopped" if finished_snap.get("status") == "stopped" else "Failed"
                    self.activity_posted.emit(session, "fail_run", lbl)
                else:
                    self.activity_posted.emit(session, "done_run", "Completed")

    def _preview_finished(self, worker):
        if self._preview_worker is worker:
            self._preview_worker = None
            self._set_thinking(False)
        worker.deleteLater()

    def _show_preview_result(self, preview, action, message):
        if self.sender() is not None and self.sender() is not self._preview_worker:
            return
        if not self.task or self.task.stopped:
            return
        if not preview.success:
            self.task.stop()
            self.stop_button.setEnabled(False)
            self._stream("Orbit", f"{message}\n\nI could not prepare a safe file preview:\n\n{preview.output}")
            self.status.setText("The proposed file change was blocked.")
            if mon := _temp_monitor():
                mon.finish_run(status="failed", final_action="code_write", final_message=preview.output, error=preview.output)
            return
        paths = ", ".join(file.path for file in action.files)
        self.pending_action = action
        self.pending_snapshots = preview.snapshots
        self._stream(
            "Orbit",
            f"{message}\n\nFiles: {paths}\n\nReview the proposed diff:\n\n```diff\n{preview.output}\n```",
        )
        self.status.setText("Review the diff before applying these file changes.")
        self.approve_button.setText("✓  Approve changes")
        self._set_pending_approval(
            True,
            f"Apply file changes:  {paths}",
            "Review diff in Orbit panel · Backups created automatically",
        )
        if mon := _temp_monitor():
            mon.mark_awaiting_approval(
                action_kind="code_write",
                detail=paths,
                reason="Review proposed diff before applying file changes",
            )

    def _show_failure(self, error: str):
        if self.sender() is not None and getattr(self.sender(), "task", None) is not self.task:
            return
        if self.task and self.task.stopped:
            return
        if self.task:
            self.task.stop(status="failed")
        self.stop_button.setEnabled(False)
        self._set_thinking(False)
        self._append("Orbit", f"Planning failed: {error}")
        self.status.setText("Could not reach the configured AI provider.")
        if mon := _temp_monitor():
            mon.finish_run(status="failed", error=error, final_message=error)
        if session := (self.task_session or self.session_provider()):
            self.activity_posted.emit(session, "fail_run", f"Failed: {error[:80]}")

    def _append(self, label: str, text: str):
        self._finish_stream()
        self.messages.append((label, text))
        self._render_conversation()
        self._publish_output(label, text)

    def _publish_output(self, label: str, text: str):
        if label == "Orbit" and text:
            session = self.task_session or self.session_provider()
            if session is not None:
                self.output_ready.emit(session, text)

    @staticmethod
    def _escape_user_markdown(text: str) -> str:
        """Keep user input literal while allowing Orbit replies to use Markdown."""
        for char in "\\`*_{}[]<>":
            text = text.replace(char, f"\\{char}")
        return text

    def _render_conversation(self):
        rendered = getattr(self, "_last_rendered_count", 0)
        total = len(self.messages)

        if rendered == 0 or rendered > total:
            blocks = []
            for label, text in self.messages:
                body = self._escape_user_markdown(text) if label == "You" else text
                tag = "❯ **You**" if label == "You" else "◈ **Orbit**"
                blocks.append(f"{tag}\n\n{body}")
            self.conversation.setMarkdown("\n\n---\n\n".join(blocks))
            self._last_rendered_count = total
        elif total > rendered:
            cursor = self.conversation.textCursor()
            cursor.movePosition(QTextCursor.End)
            for label, text in self.messages[rendered:]:
                body = self._escape_user_markdown(text) if label == "You" else text
                tag = "❯ **You**" if label == "You" else "◈ **Orbit**"
                cursor.insertBlock()
                cursor.insertMarkdown(f"---\n\n{tag}\n\n{body}")
            self._last_rendered_count = total
        else:
            if total > 0:
                blocks = []
                for lbl, txt in self.messages:
                    b = self._escape_user_markdown(txt) if lbl == "You" else txt
                    tag = "❯ **You**" if lbl == "You" else "◈ **Orbit**"
                    blocks.append(f"{tag}\n\n{b}")
                self.conversation.setMarkdown("\n\n---\n\n".join(blocks))

        cursor = self.conversation.textCursor()
        cursor.movePosition(QTextCursor.End)
        self.conversation.setTextCursor(cursor)
        self.conversation.ensureCursorVisible()

    def _finish_stream(self):
        if self.stream_message_index is None:
            return
        if self.stream_timer.isActive():
            self.stream_timer.stop()
        label, _ = self.messages[self.stream_message_index]
        self.messages[self.stream_message_index] = (label, self.stream_text)
        self.stream_index = len(self.stream_text)
        self.stream_message_index = None

    def _stream(self, label: str, text: str, on_done=None):
        """The provider already returned complete text: render it once, immediately."""
        started = perf_counter()
        self._finish_stream()
        self.stream_timer.stop()
        self._publish_output(label, text)
        self.stream_text = text
        self.stream_index = len(text)
        self.stream_done = None
        self.messages.append((label, text))
        self.stream_message_index = None
        self._render_conversation()
        PROVIDER_RUNTIME.record("render", elapsed_seconds=perf_counter() - started, response_chars=len(text))
        if on_done:
            on_done()

    def _stream_next_chunk(self):
        if self.stream_index >= len(self.stream_text):
            self.stream_timer.stop()
            self.stream_message_index = None
            if self.stream_done:
                self.stream_done()
            return
        chunk = self.stream_text[self.stream_index:self.stream_index + 18]
        if self.stream_message_index is not None:
            label, current = self.messages[self.stream_message_index]
            self.messages[self.stream_message_index] = (label, current + chunk)
        self._render_conversation()
        self.stream_index += len(chunk)

    def approve(self):
        if self.pending_roadmap is not None:
            roadmap = self.pending_roadmap
            session = self.task_session or self.session_provider()
            if session is None:
                self.pending_roadmap = None
                self.approve_button.setText("✓  Approve & run")
                self._set_pending_approval(False)
                self._append("Orbit", "The workspace session is no longer available.")
                return
            if self.task_cwd is not None and session.shell.ctx.cwd != self.task_cwd:
                self.stop_task()
                self._append("Orbit", "The task directory changed after review. Please request a fresh roadmap.")
                return
            self.pending_roadmap = None
            self.approve_button.setText("✓  Approve & run")
            self._set_pending_approval(False)
            planner = self._ensure_planner(session)
            self._append("Orbit", f"Approved. Implementing `{roadmap.title}` step by step.")
            self._start_project_agent(session, planner, roadmap.task, "implement", roadmap=roadmap)
            return
        if self.pending_action:
            action = self.pending_action
            snapshots = self.pending_snapshots
            if self.task_session.shell.ctx.cwd != self.task_cwd:
                self.stop_task()
                self._append("Orbit", "The task directory changed after review. Please request a fresh proposal.")
                return
            self.pending_action = None
            self.pending_snapshots = None
            self.approve_button.setText("✓  Approve & run")
            self._set_pending_approval(False)
            self.executing = True
            if mon := _temp_monitor():
                mon.record_event(
                    category="approval",
                    kind="approved",
                    title=f"Approved {action.action}",
                    badge=action.command[:90] if action.command else (
                        ", ".join(f.path for f in action.files)[:90] if action.files else action.action
                    ),
                    status="running",
                    phase="Executing",
                )
            self.action_requested.emit(action, True, snapshots)
            if action.action == "code_write":
                self._append("Orbit", "Approved. Applying the reviewed file changes with backups.")
                self.status.setText("Applying approved file changes.")
            elif action.action in {"tool", "browser", "screenshot"}:
                from ai.risk import classify_risk
                from ai.risk_classifier import get_risk_classifier
                active_taint = getattr(self.task, "taint", None) if self.task else None
                arg_desc = action.command or f"{action.tool} {action.tool_args}".strip()
                decision = classify_risk(action.action, arg_desc, "local", taint=active_taint)
                if decision.session_grantable and not (active_taint and active_taint.is_tainted):
                    grant_key = "tool"
                    desc_low = str(arg_desc).lower()
                    if desc_low.startswith("pc "):
                        grant_key = "pc_control"
                    elif desc_low.startswith(("start_background", "stop_task")):
                        grant_key = "background_process"
                    get_risk_classifier().session_grant.grant(grant_key)
                self._append("Orbit", f"Approved. Executing `{action.tool or action.action}`.")
                self.status.setText(f"Executing approved {action.tool or action.action}.")
            else:
                self._append("Orbit", "Approved. Executing in the active terminal; the output will appear there.")
                self.status.setText("Executing approved command in the active terminal.")
            return
        self.approve_button.setText("✓  Approve & run")
        self._set_pending_approval(False)

    def reject_pending(self):
        """User explicitly clicked No / Dismiss on a pending Orbit action."""
        had_pending = self.pending_action is not None
        if self.pending_roadmap is not None:
            self.pending_roadmap = None
            self.dismiss()
            self._append("Orbit", "Roadmap dismissed. Nothing was changed (the roadmap file is kept for reference).")
            return
        if had_pending and self.task:
            self.task.stop(status="dismissed")
        self.dismiss()
        if had_pending:
            self._append("Orbit", "The proposed action was dismissed. Nothing was changed.")
            if mon := _temp_monitor():
                mon.finish_run(status="dismissed", final_message="The proposed action was dismissed.")

    def dismiss(self):
        if self.task:
            self.task.stop()
        self.stop_button.setEnabled(False)
        self.pending_action = None
        self.pending_snapshots = None
        self.pending_roadmap = None
        self.approve_button.setText("✓  Approve & run")
        self._set_pending_approval(False)
        self.status.setText("Type @orbit <question> in the command bar to ask Orbit.")

    def stop_task(self):
        self.continue_timer.stop()
        if self._agent_worker is not None:
            # Detach immediately so the user can continue; the thread exits at its next checkpoint.
            self._agent_worker.stop()
            self._agent_worker = None
            self._end_activity()
            if session := (self.task_session or self.session_provider()):
                self.activity_posted.emit(session, "fail_run", "Stopped.")
            self._append("Orbit", "Stopped. Files already saved keep their backups; no further patches will be applied.")
        self.dismiss()
        if mon := _temp_monitor():
            if mon.get_monitor().active_run_id():
                mon.finish_run(status="stopped", final_message="Task stopped by user.")
        if self.executing and self.task_session and self.task_session.is_busy:
            self.task_session.request_cancel()
        self.executing = False
        self.status.setText("Stopped. An in-flight request or approved write may finish; no further step will run.")
        self.worker = None
        self._preview_worker = None
        self._set_thinking(False)

    def _continue_task(self):
        if not self.task or self.task.stopped:
            self._set_thinking(False)
            return
        if self.worker and self.worker.isRunning() or self.task_session.is_busy:
            self.continue_timer.start(50)
            return
        if self.task_session.shell.ctx.cwd != self.task_cwd:
            self.stop_task()
            self._append("Orbit", "The task directory changed before the next step. Please start a fresh request.")
            return
        self._start_planning()

    def _observe_result(self, result, continue_after_result=True):
        self.executing = False
        if self.task and self.task.observe(result):
            if not continue_after_result:
                self.task.stop(status="completed" if result.success else "failed")
                self.stop_button.setEnabled(False)
                self._set_thinking(False)
                return False
            self.task_cwd = self.task_session.shell.ctx.cwd
            self.status.setText(f"Step {self.task.steps}: reviewing the result…")
            self.continue_timer.start(50)
            return True
        self.stop_button.setEnabled(False)
        self._set_thinking(False)
        return False

    def show_execution_result(self, command: str, result):
        if mon := _temp_monitor():
            mon.record_event(
                category="shell",
                kind="tool_result",
                title=f"Terminal command {'succeeded' if result.success else 'failed'}",
                badge=command[:90],
                status="ok" if result.success else "error",
                details={"command": command, "output": str(result.output or "")[:2000], "success": bool(result.success)},
            )
        continue_after_result = bool(
            self.task
            and self.task.pending
            and self.task.pending.continue_after_result
        )
        if self._observe_result(result, continue_after_result):
            return
        if result.success:
            output = str(result.output).strip()
            if command.strip().lower() == "where" and output:
                message = f"You are currently in the workspace directory `{output.splitlines()[-1]}`."
            else:
                message = f"Completed: {command}\nThe command output is now available in the active terminal."
            self._stream("Orbit", message)
            self.status.setText("Completed. Review the terminal output for the full result.")
            if mon := _temp_monitor():
                mon.finish_run(status="completed", final_action="shell", final_command=command, final_message=message)
            if self.task and self.task.planner and getattr(self.task.planner, "memory", None):
                self.task.planner.memory.add("assistant", message)
            return
        detail = result.output.strip().splitlines()[0] if result.output else "The command did not complete successfully."
        self._stream("Orbit", f"The command did not complete: {command}\n{detail}\n\nSee the terminal for full details.")
        self.status.setText("Command failed. Full diagnostics are in the terminal.")
        if mon := _temp_monitor():
            mon.finish_run(status="failed", final_action="shell", final_command=command, final_message=str(result.output or detail), error=detail)

    def show_write_result(self, result):
        if mon := _temp_monitor():
            written_paths = list(getattr(result, "written_files", None) or getattr(result, "files", None) or ())
            if result.success and written_paths:
                mon.record_files_applied([str(p) for p in written_paths])
            elif result.success and self.task and self.task.pending and getattr(self.task.pending, "files", None):
                mon.record_files_applied([fw.path for fw in self.task.pending.files])
            mon.record_event(
                category="file",
                kind="write",
                title="Approved file changes applied" if result.success else "File changes failed",
                status="ok" if result.success else "error",
                details={"output": str(result.output or "")[:2000], "success": bool(result.success)},
            )
        self._append("Orbit", result.output)
        continue_after_result = bool(
            self.task
            and self.task.pending
            and self.task.pending.continue_after_result
        )
        if self._observe_result(result, continue_after_result):
            return
        if result.success:
            self._stream("Orbit", f"The approved file changes were applied successfully.\n\n{result.output}")
            self.status.setText("File changes applied. Backups are available for overwritten files.")
            if mon := _temp_monitor():
                mon.finish_run(status="completed", final_action="code_write", final_message=str(result.output or ""))
            return
        self._stream("Orbit", f"The file changes were not applied.\n\n{result.output}")
        self.status.setText("File update failed or was blocked.")
        if mon := _temp_monitor():
            mon.finish_run(status="failed", final_action="code_write", final_message=str(result.output or ""), error=str(result.output or ""))
