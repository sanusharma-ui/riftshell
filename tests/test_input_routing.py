import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QLineEdit

from ai.actions import AgentAction
from ai.agent_run import AgentRun
from ai.llm import MemoryManager
from core.shell import Shell
from ui.input_router import is_orbit_prefix, route_input
from ui.main_window import MainWindow, OrbitPanel, TerminalSession


class InputRouterTests(unittest.TestCase):
    def test_orbit_and_short_alias_route_to_orbit(self):
        r1 = route_input("@orbit explain this project")
        self.assertEqual(r1.kind, "orbit_prompt")
        self.assertEqual(r1.payload, "explain this project")
        self.assertEqual(r1.prefix, "@orbit")
        self.assertTrue(r1.is_orbit)

        r2 = route_input("@o is folder ki sabse badi file batao")
        self.assertEqual(r2.kind, "orbit_prompt")
        self.assertEqual(r2.payload, "is folder ki sabse badi file batao")
        self.assertEqual(r2.prefix, "@o")

        r3 = route_input("  @ORBIT:   fix main.py  ")
        self.assertEqual(r3.kind, "orbit_prompt")
        self.assertEqual(r3.payload, "fix main.py")

    def test_bare_orbit_prefix_opens_panel_without_shell_execution(self):
        self.assertEqual(route_input("@orbit").kind, "orbit_empty")
        self.assertEqual(route_input("@o").kind, "orbit_empty")
        self.assertEqual(route_input("@orbit   ").kind, "orbit_empty")

    def test_unprefixed_commands_and_powershell_arrays_stay_in_shell(self):
        for raw in (
            "files",
            "git status",
            "is folder ki sabse badi file batao",
            "@(1, 2, 3)",
            "@{name='riftshell'}",
            "@october",
            "@echo off",
        ):
            with self.subTest(raw=raw):
                routed = route_input(raw, orbit_pending=True)
                self.assertEqual(routed.kind, "shell")
                self.assertFalse(is_orbit_prefix(raw))

    def test_pending_approval_recognizes_explicit_orbit_decisions(self):
        self.assertEqual(route_input("@orbit yes", orbit_pending=True).kind, "orbit_approve")
        self.assertEqual(route_input("@o y", orbit_pending=True).kind, "orbit_approve")
        self.assertEqual(route_input("@orbit no", orbit_pending=True).kind, "orbit_reject")
        self.assertEqual(route_input("@o n", orbit_pending=True).kind, "orbit_reject")
        follow_up = route_input("@orbit change the filename first", orbit_pending=True)
        self.assertEqual(follow_up.kind, "orbit_prompt")


class UnifiedSingleInputUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["routing-tests", "-platform", "offscreen"])

    def _prefs(self):
        return {
            "font_family": "Consolas",
            "font_size": 11,
            "theme": "ember-grove",
            "confirm_risky": True,
        }

    def test_orbit_panel_is_output_only_with_zero_input_bars(self):
        with patch("ui.main_window.native_dependency_error", return_value="no native"):
            session = TerminalSession(Shell(), "Test", self._prefs())
        panel = OrbitPanel(lambda: session)
        try:
            self.assertEqual(panel.findChildren(QLineEdit), [])
        finally:
            panel.deleteLater()
            session.deleteLater()

    def test_command_input_chip_and_tab_completion_for_orbit(self):
        with patch("ui.main_window.native_dependency_error", return_value="no native"):
            session = TerminalSession(Shell(), "Test", self._prefs())
        try:
            self.assertTrue(session.orbit_chip.isHidden())
            self.assertEqual(session.run_button.text(), "")
            self.assertFalse(bool(session.run_button.property("hasText")))

            session.input.setText("@or")
            tab_event = QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Tab, Qt.NoModifier, "\t")
            session.input.keyPressEvent(tab_event)
            self.assertEqual(session.input.text(), "@orbit ")
            self.assertFalse(session.orbit_chip.isHidden())
            self.assertTrue(session.seg_ai_btn.isChecked())
            self.assertTrue(bool(session.run_button.property("hasText")))
            self.assertIn("Ask Orbit", session.run_button.toolTip())

            # Shift+Enter inserts a newline without submitting and grows textarea height
            h_single = session.input.height()
            shift_enter = QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Return, Qt.ShiftModifier, "\n")
            session.input.keyPressEvent(shift_enter)
            self.assertIn("\n", session.input.text())
            self.assertGreater(session.input.height(), h_single)

            session.input.setText("files")
            self.assertTrue(session.orbit_chip.isHidden())
            self.assertTrue(session.seg_shell_btn.isChecked())
            self.assertIn("Run", session.run_button.toolTip())
        finally:
            session.deleteLater()

    def test_orbit_prompt_routes_to_panel_without_duplicating_reply_in_terminal(self):
        with patch("ui.main_window.native_dependency_error", return_value="no native"), patch(
            "ui.main_window.UpdateController"
        ) as fake_updater:
            fake_updater.return_value.check = Mock()
            window = MainWindow()
        try:
            session = window.current_session()
            self.assertTrue(window._right_collapsed)

            with patch.object(window.orbit, "_start_planning") as start_planning:
                session.input.setText("@orbit explain this workspace")
                self.assertTrue(session.run_command())
                # Keep user on the main screen without force-opening the side panel
                self.assertTrue(window._right_collapsed)
                start_planning.assert_called_once()
                self.assertEqual(window.orbit.task.objective, "explain this workspace")

            # Orbit reply & live instructions render directly on the main terminal screen
            window.orbit._show_plan(AgentAction("respond", "Orbit exclusive answer 42."))
            self.assertIn("Orbit exclusive answer 42.", window.orbit.conversation.toPlainText())
            self.assertIn("Orbit exclusive answer 42.", session.console.toPlainText())
        finally:
            window.orbit.stop_task()
            window.close()
            window.deleteLater()

    def test_flashing_approval_bar_above_input_approves_and_dismisses_cleanly(self):
        with patch("ui.main_window.native_dependency_error", return_value="no native"), patch(
            "ui.main_window.UpdateController"
        ) as fake_updater:
            fake_updater.return_value.check = Mock()
            window = MainWindow()
        try:
            session = window.current_session()
            window.orbit.task = AgentRun("Run verification")
            window.orbit.task_session = session
            window.orbit.task_cwd = session.shell.ctx.cwd

            risky = AgentAction("shell", command="run python verify.py", message="Verify build")
            window.orbit._show_plan(risky)

            self.assertTrue(session.approval_bar.is_active)
            self.assertFalse(session.approval_bar.isHidden())
            self.assertTrue(session.approval_bar.pulse_active)
            self.assertIn("run python verify.py", session.approval_bar.title_label.text())

            # Clicking No / Dismiss clears the flashing bar and keeps workspace untouched
            session.approval_bar.no_button.click()
            self.assertFalse(session.approval_bar.is_active)
            self.assertTrue(session.approval_bar.isHidden())
            self.assertFalse(session.approval_bar.pulse_active)
            self.assertIsNone(window.orbit.pending_action)
            self.assertIn("dismissed", window.orbit.conversation.toPlainText().lower())

            # Propose again and click Yes / Approve
            window.orbit.task = AgentRun("Run verification again")
            window.orbit.task_session = session
            window.orbit.task_cwd = session.shell.ctx.cwd
            window.orbit._show_plan(risky)
            self.assertTrue(session.approval_bar.is_active)

            emitted = []
            window.orbit.action_requested.disconnect()
            window.orbit.action_requested.connect(lambda *args: emitted.append(args))
            session.approval_bar.yes_button.click()
            self.assertFalse(session.approval_bar.is_active)
            self.assertFalse(session.approval_bar.pulse_active)
            self.assertEqual(len(emitted), 1)
            self.assertTrue(emitted[0][1])
        finally:
            window.orbit.stop_task()
            window.close()
            window.deleteLater()


class LegacyMemoryMigrationTests(unittest.TestCase):
    def test_sanushell_memory_file_migrates_to_riftshell(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder)
            legacy = root / ".sanushell_ai_memory.json"
            modern = root / ".riftshell_ai_memory.json"
            payload = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
            legacy.write_text(json.dumps(payload), encoding="utf-8")

            manager = MemoryManager(str(modern), limit=6, enabled=True)
            loaded = manager.load()
            self.assertEqual(loaded, payload)
            self.assertTrue(modern.exists())
            self.assertFalse(legacy.exists())


if __name__ == "__main__":
    unittest.main()
