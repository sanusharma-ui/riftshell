import unittest
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ai.actions import AgentAction
from ai.agent_run import AgentRun
from ai.llm import AgentPlanner
from core.shell import Shell
from test_workspace_agent import make_config, SequencedGemini

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication
from ui.main_window import OrbitPanel, MainWindow, OrbitWorker, CommandWorker


class AgentRunTests(unittest.TestCase):
    def test_results_drive_next_action_then_final_answer(self):
        planner = AgentPlanner(make_config(Path.cwd()), ["where", "files"], [])
        planner._gemini = SequencedGemini(
            {"action": "shell", "command": "where", "message": "Checking location.", "continue_after_result": True},
            {"action": "shell", "command": "files", "message": "Checking files.", "continue_after_result": True},
            {"action": "respond", "message": "The folder contains main.py."},
        )
        task = AgentRun("Find the current folder and list its files", planner=planner)
        task.accept(planner.plan(task.objective))
        self.assertTrue(task.observe(SimpleNamespace(success=True, output="D:/demo")))
        action = task.accept(planner.continue_task(task.objective, task.observations))
        self.assertEqual(action.command, "files")
        task.observe(SimpleNamespace(success=True, output="main.py"))
        final = task.accept(planner.continue_task(task.objective, task.observations))
        self.assertEqual(final.action, "respond")
        self.assertTrue(task.stopped)
        self.assertIn("D:/demo", planner._gemini.prompts[1])
        self.assertIn("main.py", planner._gemini.prompts[2])

    def test_failure_is_evidence_and_duplicate_is_blocked(self):
        task = AgentRun("Check files")
        command = AgentAction("shell", command="files")
        task.accept(command)
        task.observe(SimpleNamespace(success=False, output="Access denied"))
        self.assertFalse(task.observations[0]["success"])
        self.assertEqual(task.accept(command).action, "respond")
        self.assertTrue(task.stopped)

    def test_stop_ignores_late_results(self):
        task = AgentRun("Check files")
        task.accept(AgentAction("shell", command="files"))
        task.stop()
        self.assertFalse(task.observe(SimpleNamespace(success=True, output="late result")))
        self.assertEqual(task.observations, [])

    def test_step_budget_and_output_bound(self):
        task = AgentRun("Inspect", max_steps=1)
        task.accept(AgentAction("shell", command="where"))
        task.observe(SimpleNamespace(success=True, output="x" * 10000))
        self.assertEqual(len(task.observations[0]["output"]), 6000)
        self.assertEqual(task.accept(AgentAction("shell", command="files")).action, "respond")

    def test_natural_query_reaches_model_instead_of_static_routing(self):
        planner = AgentPlanner(make_config(Path.cwd()), ["files"], [])
        planner._gemini = SequencedGemini({"action": "respond", "message": "Here is what a file system does."},
                                         workspace_routing=False)
        action = planner.plan("Tell me how file systems work")
        self.assertEqual(action.action, "respond")
        self.assertEqual(len(planner._gemini.prompts), 1)

    def test_continuation_does_not_allow_other_file_target(self):
        planner = AgentPlanner(make_config(Path.cwd()), [], [])
        planner._gemini = SequencedGemini({"action": "code_write", "files": [{"path": "other.py", "content": "oops"}]})
        action = planner.continue_task("Fix app.py", [{"success": True, "output": "saved"}])
        self.assertEqual(action.action, "respond")
        self.assertIn("blocked", action.message)

    def test_related_file_inspection_can_continue(self):
        planner = AgentPlanner(make_config(Path.cwd()), [], [])
        planner._gemini = SequencedGemini(
            {"action": "inspect", "paths": ["ai/actions.py"], "objective": "Understand action types"},
            {"action": "respond", "message": "The planner returns a structured action."},
        )
        action = planner.plan("Explain ai/agent_run.py")
        self.assertEqual(action.action, "respond")
        self.assertIn("structured action", action.message)
        self.assertEqual(len(planner._gemini.prompts), 2)

    def test_worker_uses_result_continuation(self):
        planner = Mock()
        planner.continue_task.return_value = AgentAction("respond", "Checked the result.")
        task = AgentRun("Check files", planner=planner)
        task.observations.append({"success": True, "output": "main.py"})
        worker = OrbitWorker(Mock(), task.objective, task=task)
        with patch("ui.main_window.load_desktop_config", return_value=make_config(Path.cwd())):
            worker.run()
        planner.continue_task.assert_called_once_with(task.objective, task.observations)
        planner.plan.assert_not_called()

    def test_stopped_planner_does_not_call_provider(self):
        planner = AgentPlanner(make_config(Path.cwd()), [], [], cancelled=lambda: True)
        planner._call_provider = Mock()
        action = planner.plan("Explain dependency injection")
        self.assertEqual(action.action, "respond")
        planner._call_provider.assert_not_called()

    def test_requested_file_stays_bound_to_original_directory(self):
        planner = AgentPlanner(make_config(Path.cwd()), [], [])
        planner._task_origin_dir = Path.cwd()
        planner.current_dir_provider = lambda: Path.cwd() / "ai"
        planner._gemini = SequencedGemini({"action": "code_write", "files": [{"path": "app.py", "content": "wrong directory"}]})
        action = planner.continue_task("Fix app.py", [{"success": True, "output": "changed directory"}])
        self.assertEqual(action.action, "respond")
        self.assertIn("blocked", action.message)


class OrbitLoopUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.session = SimpleNamespace(shell=SimpleNamespace(ctx=SimpleNamespace(cwd=Path.cwd())), is_busy=False, native=None)
        self.panel = OrbitPanel(lambda: self.session)
        self.panel.task = AgentRun("Inspect the project")
        self.panel.task_session = self.session
        self.panel.task_cwd = Path.cwd()
        self.emitted = []
        self.panel.action_requested.connect(lambda *args: self.emitted.append(args))

    def tearDown(self):
        self.panel.stop_task()
        self.panel.stream_timer.stop()
        self.panel.close()
        self.panel.deleteLater()

    def test_risky_next_step_waits_for_its_own_approval(self):
        action = AgentAction("shell", command="run python check.py")
        self.panel._show_plan(action)
        self.assertEqual(self.emitted, [])
        self.assertIs(self.panel.pending_action, action)
        self.panel.approve()
        self.assertEqual(self.emitted, [(action, True, None)])
        self.assertFalse(self.panel.can_accept_input)

    def test_stop_discards_late_planner_action(self):
        self.panel.stop_task()
        self.panel._show_plan(AgentAction("shell", command="files"))
        self.assertEqual(self.emitted, [])

    def test_incomplete_reply_resets_controls_without_completed_label(self):
        self.panel.task.steps = 2
        self.panel._set_thinking(True)
        self.panel._show_plan(AgentAction("respond", "Verification still failing.", outcome="incomplete"))
        self.assertNotIn("Task completed", self.panel.messages[-1][1])
        self.assertTrue(self.panel.task.stopped)
        self.assertFalse(self.panel.stop_button.isEnabled())
        self.assertTrue(self.panel.can_accept_input)

    def test_directory_change_invalidates_review(self):
        self.panel._show_plan(AgentAction("shell", command="run python check.py"))
        self.session.shell.ctx.cwd = Path.cwd().parent
        self.panel.approve()
        self.assertEqual(self.emitted, [])
        self.assertTrue(self.panel.task.stopped)

    def test_tab_switch_keeps_original_execution_session(self):
        self.session.input = Mock()
        self.session.run_command = Mock(return_value=True)
        other = Mock()
        window = SimpleNamespace(orbit=self.panel, current_session=lambda: other)
        MainWindow._run_orbit_action(window, AgentAction("shell", command="files"))
        self.session.run_command.assert_called_once_with(approval_granted=False, from_orbit=True)
        other.run_command.assert_not_called()

    def test_orbit_output_is_published_once_to_the_original_terminal(self):
        outputs = []
        self.panel.output_ready.connect(lambda session, text: outputs.append((session, text)))
        other = Mock()
        self.panel.session_provider = lambda: other
        self.panel._stream("Orbit", "Requested result")
        self.panel._stream_next_chunk()
        self.panel._finish_stream()
        self.panel._append("You", "follow up")
        self.assertEqual(outputs, [(self.session, "Requested result")])

    def test_complete_reply_is_visible_immediately_without_timer_or_duplicate_callback(self):
        text = "## Result\n\n" + "Complete answer. " * 400
        done = Mock()
        with patch.object(self.panel, "_render_conversation", wraps=self.panel._render_conversation) as render:
            self.panel._stream("Orbit", text, on_done=done)
            self.assertEqual(self.panel.messages[-1], ("Orbit", text))
            self.assertIn("Complete answer.", self.panel.conversation.toPlainText())
            self.assertFalse(self.panel.stream_timer.isActive())
            self.panel._stream_next_chunk()
            render.assert_called_once()
        done.assert_called_once()

    def test_incremental_replies_keep_markdown_and_literal_user_input(self):
        self.panel._append("You", "<b>literal</b> **input**")
        self.panel._stream("Orbit", "## Result\n\n**Formatted** reply with `code`.")
        plain = self.panel.conversation.toPlainText()
        self.assertIn("<b>literal</b> **input**", plain)
        self.assertIn("Formatted reply with code.", plain)
        self.assertNotIn("**Formatted**", plain)
        self.assertNotIn("## Result", plain)

    def test_final_reply_unlocks_ui_before_worker_cleanup(self):
        self.panel._set_thinking(True)
        self.panel.stop_button.setEnabled(True)
        self.panel._show_plan(AgentAction("respond", "Finished."))
        self.assertTrue(self.panel.can_accept_input)
        self.assertFalse(self.panel.thinking_timer.isActive())
        self.assertFalse(self.panel.stop_button.isEnabled())

    def test_stop_unlocks_input_and_ignores_old_worker_after_new_task(self):
        old = OrbitWorker(Mock(), "old task", self.panel, task=self.panel.task)
        old.planned.connect(self.panel._show_plan)
        old.failed.connect(self.panel._show_failure)
        self.panel.worker = old
        self.panel._set_thinking(True)
        self.panel.stop_task()
        self.assertTrue(self.panel.can_accept_input)
        self.assertFalse(self.panel.thinking_timer.isActive())
        self.panel.task = AgentRun("new task")
        before = list(self.panel.messages)
        old.planned.emit(AgentAction("shell", command="files"))
        old.failed.emit("late failure")
        self.assertEqual(self.panel.messages, before)
        self.assertEqual(self.emitted, [])
        self.assertFalse(self.panel.task.stopped)
        self.panel._planning_finished(old)

    def test_retry_status_is_ignored_after_stop(self):
        worker = OrbitWorker(Mock(), "task", task=self.panel.task)
        self.panel.worker = worker
        worker.progress.connect(self.panel._show_provider_progress)
        worker.progress.emit("Waiting for Groq")
        self.assertEqual(self.panel.status.text(), "Waiting for Groq")
        self.panel.stop_task()
        stopped_status = self.panel.status.text()
        worker.progress.emit("late update")
        self.assertEqual(self.panel.status.text(), stopped_status)
        self.panel.worker = None

    def test_provider_retry_keeps_risky_command_behind_one_approval(self):
        from ai.provider_runtime import ProviderRuntime
        from test_provider_runtime import FakeClock, RateLimitError
        clock = FakeClock()
        planner = AgentPlanner(make_config(Path.cwd()), ["run"], [])
        planner.provider_runtime = ProviderRuntime(clock=clock, sleep=clock.sleep)
        planner._call_provider = Mock(side_effect=[
            '{"action":"inspect","paths":[],"message":""}',
            RateLimitError(headers={"retry-after": "1"}),
            '{"action":"shell","command":"run python check.py","message":"Check project"}',
        ])
        self.panel.task.planner = planner
        worker = OrbitWorker(Mock(), "Help me verify this project", task=self.panel.task)
        worker.planned.connect(self.panel._show_plan)
        with patch("ui.main_window.load_desktop_config", return_value=make_config(Path.cwd())):
            worker.run()
        self.assertEqual(planner._call_provider.call_count, 3)
        self.assertEqual(self.emitted, [])
        self.assertEqual(self.panel.pending_action.command, "run python check.py")
        self.panel.approve()
        self.panel.approve()
        self.assertEqual(len(self.emitted), 1)
        self.assertTrue(self.emitted[0][1])

    def test_result_schedules_continuation_without_unlocking_input(self):
        self.panel._show_plan(AgentAction("shell", command="files", continue_after_result=True))
        self.panel.show_execution_result("files", SimpleNamespace(success=True, output="main.py"))
        self.assertTrue(self.panel.continue_timer.isActive())
        self.assertFalse(self.panel.can_accept_input)
        self.assertEqual(self.panel.task.observations[0]["output"], "main.py")

    def test_one_step_command_completes_locally_without_second_model_call(self):
        self.panel._show_plan(AgentAction("shell", command="where"))
        self.panel.show_execution_result("where", SimpleNamespace(success=True, output=str(Path.cwd())))
        self.assertFalse(self.panel.continue_timer.isActive())
        self.assertTrue(self.panel.can_accept_input)
        self.assertTrue(self.panel.task.stopped)
        self.assertIn("You are currently in the workspace directory", self.panel.stream_text)

    def test_show_me_folders_worker_output_and_input_unlock_without_model(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            root = Path(temp)
            (root / "Visible Folder").mkdir()
            (root / "notes.txt").write_text("not a folder", encoding="utf-8")
            self.session.shell = Shell(start_dir=root, workspace_root=root, allow_outside_workspace=False)
            self.panel.task_cwd = root
            self.panel.task = AgentRun("show me folders")
            self.panel._set_thinking(True)
            worker = OrbitWorker(self.session.shell, self.panel.task.objective, task=self.panel.task)
            failures = []
            worker.failed.connect(failures.append)
            worker.planned.connect(self.panel._show_plan)
            with patch("ui.main_window.load_desktop_config", return_value=make_config(root)), \
                 patch.object(AgentPlanner, "_ensure_provider", side_effect=AssertionError("provider initialized")), \
                 patch.object(AgentPlanner, "_request_model_action", side_effect=AssertionError("model called")), \
                 patch.object(AgentPlanner, "continue_task", side_effect=AssertionError("continued")):
                worker.run()
                self.assertEqual(failures, [])
                self.assertEqual(len(self.emitted), 1)
                action, approved, snapshots = self.emitted[0]
                self.assertEqual(action.command, "folders")
                self.assertFalse(approved)
                self.assertIsNone(snapshots)
                results = []
                command_worker = CommandWorker(self.session.shell, action.command)
                command_worker.result_ready.connect(results.append)
                command_worker.run()
                self.assertEqual(len(results), 1)
                self.assertTrue(results[0].success)
                self.assertIn("Visible Folder", results[0].output)
                self.assertNotIn("notes.txt", results[0].output)
                self.panel.show_execution_result(action.command, results[0])
                self.assertFalse(self.panel.continue_timer.isActive())
                self.assertTrue(self.panel.task.stopped)
                self.assertTrue(self.panel.can_accept_input)
                self.assertFalse(self.panel.executing)

    def test_command_exception_returns_a_failure_result(self):
        shell = Mock()
        shell.execute_line.side_effect = RuntimeError("command error")
        worker = CommandWorker(shell, "files")
        results = []
        worker.result_ready.connect(results.append)
        worker.run()
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].success)
        self.assertIn("command error", results[0].output)
