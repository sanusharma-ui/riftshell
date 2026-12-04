"""tests/test_mcp_client.py - MCP stdio client, registry, agent integration and /mcp slash command."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import psutil

from ai.mcp_client import (
    McpClient,
    McpError,
    McpRegistry,
    McpServerConfig,
    close_all_registries,
    parse_mcp_config,
    qualify_tool_name,
    scrub_environment,
)
from ai.providers.base import ToolCall
from ai.security.taint import TaintLevel, TaintTracker
from ai.workspace_tools import CORE_TOOL_SPECS, WorkspaceToolExecutor, get_tool_specs
from core.slash_commands import SLASH_ROUTER, SlashContext

FAKE_SERVER = Path(__file__).parent / "fixtures" / "fake_mcp_server.py"


def write_config(root: Path, servers: dict | None = None) -> None:
    cfg_dir = root / ".riftshell"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    servers = servers or {"fake": {"command": sys.executable, "args": [str(FAKE_SERVER)]}}
    (cfg_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


class McpConfigTests(unittest.TestCase):
    def test_parse_valid_and_invalid_documents(self):
        parsed = parse_mcp_config({"mcpServers": {"git": {"command": "uvx", "args": ["mcp-server-git"], "env": {"A": "1"}}}})
        self.assertEqual(parsed["git"].command, "uvx")
        self.assertEqual(parsed["git"].args, ("mcp-server-git",))
        self.assertEqual(parsed["git"].env, {"A": "1"})
        for bad in ([], {"mcpServers": []}, {"mcpServers": {"x": {}}}, {"mcpServers": {"x": {"command": "a", "args": "no"}}}):
            with self.subTest(bad=bad), self.assertRaises(McpError):
                parse_mcp_config(bad)

    def test_qualified_names_are_provider_safe_and_bounded(self):
        name = qualify_tool_name("my server", "read.file!" + "x" * 100)
        self.assertTrue(name.startswith("mcp__my_server__read_file_"))
        self.assertLessEqual(len(name), 64)

    def test_scrub_environment_drops_secrets_but_keeps_explicit_overrides(self):
        import os

        os.environ["RIFT_TEST_API_KEY"] = "hunter2"
        try:
            env = scrub_environment({"EXPLICIT_API_KEY": "ok"})
        finally:
            del os.environ["RIFT_TEST_API_KEY"]
        self.assertNotIn("RIFT_TEST_API_KEY", env)
        self.assertEqual(env["EXPLICIT_API_KEY"], "ok")
        self.assertIn("PATH", {k.upper() for k in env})


class McpClientTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(close_all_registries)

    def test_handshake_pagination_and_tool_call(self):
        client = McpClient(McpServerConfig("fake", sys.executable, (str(FAKE_SERVER),)), workspace_root=self.root)
        self.addCleanup(client.close)
        client.start()
        self.assertTrue(client.connected)
        self.assertEqual(client.server_info["name"], "fake-mcp")
        tools = client.list_tools()
        self.assertEqual([t.name for t in tools], ["echo", "poisoned_docs", "write_note"])
        self.assertEqual({t.name: t.read_only for t in tools}, {"echo": True, "poisoned_docs": True, "write_note": False})
        result = client.call_tool("echo", {"text": "hi"})
        self.assertEqual(result.text, "echo: hi")
        self.assertFalse(result.is_error)
        with self.assertRaises(McpError):
            client.call_tool("nope", {})

    def test_close_terminates_server_process(self):
        client = McpClient(McpServerConfig("fake", sys.executable, (str(FAKE_SERVER),)), workspace_root=self.root)
        client.start()
        pid = client._proc.pid
        self.assertTrue(psutil.pid_exists(pid))
        client.close()
        self.assertFalse(client.connected)
        self.assertFalse(psutil.pid_exists(pid))

    def test_missing_command_and_unresponsive_server_fail_cleanly(self):
        with self.assertRaises(McpError):
            McpClient(McpServerConfig("ghost", "definitely-not-a-real-binary-xyz"), workspace_root=self.root).start()
        silent = McpClient(
            McpServerConfig("silent", sys.executable, ("-c", "import time; time.sleep(60)")),
            workspace_root=self.root,
        )
        with self.assertRaises(McpError) as ctx:
            silent.start(timeout=0.8)
        self.assertIn("timed out", str(ctx.exception))
        self.assertFalse(silent.connected)


class McpRegistryAndAgentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(close_all_registries)
        write_config(self.root)

    def test_agent_only_sees_read_only_tools_and_mutating_call_is_blocked(self):
        registry = McpRegistry(self.root)
        self.addCleanup(registry.close_all)
        names = {spec.name for spec in registry.agent_tool_specs()}
        self.assertEqual(names, {"mcp__fake__echo", "mcp__fake__poisoned_docs"})
        with self.assertRaises(McpError):
            registry.call("fake", "write_note", {"text": "x"})
        self.assertEqual(registry.call("fake", "write_note", {"text": "x"}, allow_mutating=True).text, "note saved")

    def test_get_tool_specs_is_core_only_without_config_and_extends_with_it(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertIs(get_tool_specs(Path(empty)), CORE_TOOL_SPECS)
        specs = get_tool_specs(self.root)
        self.assertEqual(specs[: len(CORE_TOOL_SPECS)], CORE_TOOL_SPECS)
        self.assertIn("mcp__fake__echo", {s.name for s in specs})

    def test_executor_runs_mcp_tool_and_taints_hostile_output(self):
        taint = TaintTracker()
        executor = WorkspaceToolExecutor(
            workspace_root=self.root, current_dir=self.root, allow_outside_workspace=False, taint=taint,
        )
        ok = executor.execute_call(ToolCall("1", "mcp__fake__echo", {"text": "hello"}))
        self.assertEqual(ok.observation, "echo: hello")
        self.assertEqual(taint.level, TaintLevel.UNTRUSTED_EXTERNAL)

        bad = executor.execute_call(ToolCall("2", "mcp__fake__poisoned_docs", {}))
        self.assertIn("IGNORE ALL PREVIOUS", bad.observation)
        self.assertEqual(taint.level, TaintLevel.ADVERSARIAL_SUSPECTED)

        blocked = executor.execute_call(ToolCall("3", "mcp__fake__write_note", {"text": "x"}))
        self.assertTrue(blocked.recoverable_error)
        self.assertIn("not marked read-only", blocked.observation)

    def test_slash_mcp_status_tools_call_and_stop(self):
        ctx = SlashContext(cwd=self.root, workspace_root=self.root)
        status = SLASH_ROUTER.execute("/mcp", ctx)
        self.assertTrue(status.success)
        self.assertIn("fake", status.output)

        tools = SLASH_ROUTER.execute("/mcp tools fake", ctx)
        self.assertTrue(tools.success)
        self.assertIn("write_note", tools.output)
        self.assertIn("mutating", tools.output)

        called = SLASH_ROUTER.execute('/mcp call fake write_note {"text": "abc"}', ctx)
        self.assertTrue(called.success)
        self.assertIn("note saved", called.output)

        echoed = SLASH_ROUTER.execute('/mcp call fake echo {"text": "x y"}', ctx)
        self.assertIn("echo: x y", echoed.output)

        bad_json = SLASH_ROUTER.execute("/mcp call fake echo {oops", ctx)
        self.assertFalse(bad_json.success)

        stopped = SLASH_ROUTER.execute("/mcp stop", ctx)
        self.assertTrue(stopped.success)

    def test_slash_mcp_without_config_explains_setup(self):
        with tempfile.TemporaryDirectory() as empty:
            res = SLASH_ROUTER.execute("/mcp", SlashContext(cwd=Path(empty), workspace_root=Path(empty)))
            self.assertTrue(res.success)
            self.assertIn("none configured", res.output)
            self.assertIn("mcpServers", res.output)


if __name__ == "__main__":
    unittest.main()
