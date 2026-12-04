"""tests/test_job_objects_and_blocks.py - Windows Job Objects, command blocks, and trace statistics."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import psutil

from core.command_blocks import build_command_badge, format_duration
from core.job_object import ProcessJob
from core.trace_stats import percentile, summarize_spans


class CommandBlockTests(unittest.TestCase):
    def test_duration_formatting_boundaries(self):
        cases = {
            None: "-",
            -1: "-",
            0: "0 ms",
            412.4: "412 ms",
            999.6: "1.00 s",
            1000: "1.00 s",
            1240: "1.24 s",
            59_990: "59.99 s",
            60_000: "1m 00s",
            123_000: "2m 03s",
            3_900_000: "1h 05m",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(format_duration(value), expected)

    def test_badges_for_success_failure_and_interrupt(self):
        ok = build_command_badge(0, 412)
        self.assertTrue(ok.ok)
        self.assertEqual(ok.text, "ok \u00b7 412 ms")
        self.assertEqual(ok.glyph, "\u2713")
        fail = build_command_badge(2, 1500)
        self.assertFalse(fail.ok)
        self.assertEqual(fail.text, "exit 2 \u00b7 1.50 s")
        self.assertEqual(fail.glyph, "\u2715")
        self.assertEqual(build_command_badge(130, 10).text, "interrupted \u00b7 10 ms")
        self.assertEqual(build_command_badge(-1073741510, 10).text, "interrupted \u00b7 10 ms")
        self.assertEqual(build_command_badge(0, 10, cancelled=True).text, "interrupted \u00b7 10 ms")
        self.assertTrue(build_command_badge(None, None).ok)


class TraceStatsTests(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        values = [10.0, 20.0, 30.0, 40.0, 50.0]
        self.assertEqual(percentile(values, 50), 30.0)
        self.assertEqual(percentile(values, 95), 50.0)
        self.assertEqual(percentile([7.0], 95), 7.0)
        with self.assertRaises(ValueError):
            percentile([], 50)

    def test_summarize_groups_by_stage_and_ignores_untimed_or_invalid(self):
        events = [
            {"stage": "planning", "elapsed_seconds": 1.0},
            {"stage": "planning", "elapsed_seconds": 3.0},
            {"stage": "render", "elapsed_seconds": 0.01},
            {"stage": "input_ready"},
            {"stage": "planning", "elapsed_seconds": True},
            {"stage": "planning", "elapsed_seconds": -5},
        ]
        stats = summarize_spans(events)
        self.assertEqual([s.stage for s in stats], ["planning", "render"])
        planning = stats[0]
        self.assertEqual(planning.count, 2)
        self.assertAlmostEqual(planning.p50_ms, 1000.0)
        self.assertAlmostEqual(planning.max_ms, 3000.0)
        self.assertAlmostEqual(planning.total_ms, 4000.0)


@unittest.skipUnless(sys.platform == "win32", "Job Objects are Windows-only")
class ProcessJobTests(unittest.TestCase):
    PARENT = (
        "import os, subprocess, sys, time\n"
        "flag = sys.argv[1]\n"
        "while not os.path.exists(flag):\n"
        "    time.sleep(0.02)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(120)\n"
    )

    def _spawn_tree(self, directory: Path):
        flag = directory / "go.flag"
        parent = subprocess.Popen(
            [sys.executable, "-c", self.PARENT, str(flag)],
            stdout=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        return parent, flag

    def test_terminate_kills_descendants_spawned_after_assignment(self):
        job = ProcessJob()
        if not job.available:
            self.skipTest(f"Job Objects unavailable here: {job.error}")
        self.addCleanup(job.close)
        with tempfile.TemporaryDirectory() as tmp:
            parent, flag = self._spawn_tree(Path(tmp))
            if not job.assign(parent.pid):
                self.skipTest(f"Process could not be assigned to a job here: {job.error}")
            flag.write_text("go", encoding="utf-8")
            grandchild_pid = int(parent.stdout.readline().decode().strip())
            self.assertTrue(psutil.pid_exists(grandchild_pid))
            self.assertGreaterEqual(job.active_processes(), 2)

            self.assertTrue(job.terminate())
            parent.wait(timeout=10)
            deadline = time.time() + 10
            while psutil.pid_exists(grandchild_pid) and time.time() < deadline:
                time.sleep(0.05)
            self.assertFalse(psutil.pid_exists(grandchild_pid), "grandchild survived Job Object termination")

    def test_closing_job_handle_kills_tree_kill_on_close(self):
        job = ProcessJob()
        if not job.available:
            self.skipTest(f"Job Objects unavailable here: {job.error}")
        with tempfile.TemporaryDirectory() as tmp:
            parent, flag = self._spawn_tree(Path(tmp))
            if not job.assign(parent.pid):
                job.close()
                self.skipTest(f"Process could not be assigned to a job here: {job.error}")
            flag.write_text("go", encoding="utf-8")
            grandchild_pid = int(parent.stdout.readline().decode().strip())
            job.close()  # simulates RiftShell crashing: kernel reaps the whole tree
            deadline = time.time() + 10
            while (psutil.pid_exists(grandchild_pid) or parent.poll() is None) and time.time() < deadline:
                time.sleep(0.05)
            self.assertIsNotNone(parent.poll())
            self.assertFalse(psutil.pid_exists(grandchild_pid))

    def test_invalid_pid_and_closed_job_are_safe(self):
        job = ProcessJob()
        if not job.available:
            self.skipTest(f"Job Objects unavailable here: {job.error}")
        self.assertFalse(job.assign(0))
        self.assertFalse(job.assign(2**31 - 1))
        job.close()
        self.assertFalse(job.available)
        self.assertFalse(job.terminate())
        self.assertEqual(job.active_processes(), -1)
        job.close()  # idempotent
        self.assertTrue(os.name == "nt")


class SlashTelemetryAndFixTests(unittest.TestCase):
    def test_trace_reports_stage_percentiles_and_fix_includes_duration(self):
        from ai.provider_runtime import PROVIDER_RUNTIME
        from core.slash_commands import SLASH_ROUTER, SlashContext

        PROVIDER_RUNTIME.record("planning", elapsed_seconds=0.42, provider="gemini", outcome="ok")
        PROVIDER_RUNTIME.record("execution", elapsed_seconds=0.15, success=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = SlashContext(
                cwd=root,
                workspace_root=root,
                last_command="pytest -q",
                last_output="FAILED test_api",
                last_exit_code=1,
                last_duration_ms=1450.0,
            )
            trace_res = SLASH_ROUTER.execute("/trace 5", ctx)
            self.assertTrue(trace_res.success)
            self.assertIn("Latency by stage", trace_res.output)
            self.assertIn("p50", trace_res.output)
            self.assertIn("p95", trace_res.output)
            self.assertIn("planning", trace_res.output)

            fix_res = SLASH_ROUTER.execute("/fix", ctx)
            self.assertTrue(fix_res.success)
            self.assertIn("exit_code=1, duration=1.45 s", fix_res.orbit_prompt)

            health_res = SLASH_ROUTER.execute("/health", ctx)
            self.assertTrue(health_res.success)
            self.assertIn("Process Isolation", health_res.output)


class TerminalCommandBlockRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(["block-tests", "-platform", "offscreen"])

    def test_native_completed_appends_command_block_footer_badge(self):
        import queue
        from unittest.mock import patch

        from core.base import CommandResult
        from core.shell import Shell
        from ui.terminal.session import TerminalSession

        class _FakeTransport:
            def __init__(self, _cwd):
                self.events = queue.Queue()
                self.writes = []
                self.shell_name = "PowerShell"
                self.stopped = False

            def start(self):
                pass

            def write(self, text):
                self.writes.append(text)

            def resize(self, *_args):
                pass

            def close(self):
                self.stopped = True

        preferences = dict(font_family="Consolas", font_size=11, theme="ember-grove", confirm_risky=False)
        with patch("ui.main_window.native_dependency_error", return_value=""), patch(
            "ui.native_session.NativeTerminal", _FakeTransport
        ):
            session = TerminalSession(Shell(), "BlockTest", preferences)
        try:
            session.active_command = "python --version"
            session._native_completed(
                "python --version",
                CommandResult(output="Python 3.13", success=True, exit_code=0, duration_ms=128.0),
            )
            session.active_command = "pytest -q"
            session._native_completed(
                "pytest -q",
                CommandResult(output="1 failed", success=False, exit_code=2, duration_ms=2340.0),
            )
            rendered = session.console.toPlainText()
            self.assertIn("\u2713 ok \u00b7 128 ms", rendered)
            self.assertIn("\u2715 exit 2 \u00b7 2.34 s", rendered)
        finally:
            session.shutdown()
            session.deleteLater()


if __name__ == "__main__":
    unittest.main()
