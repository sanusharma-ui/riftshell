"""ai/mcp_client.py - Standards-based Model Context Protocol (MCP) stdio client.

Implements the client side of MCP over the ``stdio`` transport (newline-delimited
JSON-RPC 2.0): ``initialize`` handshake, ``tools/list`` (with pagination) and
``tools/call``. Design goals:

* **Zero extra dependencies** - pure stdlib, works inside the frozen Windows build.
* **Contained** - every server runs inside a kill-on-close Windows Job Object
  (``core.job_object``), so a crashed or closed RiftShell never leaves orphan servers.
* **Least privilege** - servers receive a scrubbed environment (secret-looking
  variables are dropped unless explicitly listed in the server's own ``env``).
* **Safe by default for agents** - only tools that declare the standard
  ``readOnlyHint`` annotation are exposed to the autonomous agent loop, and every
  MCP result is treated as *untrusted external data* by the taint tracker.
  Mutating tools remain reachable only by explicit user command (``/mcp call``).

Configuration lives in ``<workspace>/.riftshell/mcp.json`` using the common format::

    {"mcpServers": {"git": {"command": "uvx", "args": ["mcp-server-git"], "env": {}}}}
"""
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ai.providers.base import ToolSpec
from core.job_object import ProcessJob
from version import __version__

PROTOCOL_VERSION = "2025-06-18"
MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_RESULT_CHARS = 16_000
DEFAULT_CONNECT_TIMEOUT = 15.0
DEFAULT_CALL_TIMEOUT = 45.0
TOOL_PREFIX = "mcp__"

_SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)", re.IGNORECASE)
_NAME_SAFE = re.compile(r"[^A-Za-z0-9_-]")


class McpError(RuntimeError):
    """Raised for transport, protocol, or server-reported MCP failures."""


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""


@dataclass(frozen=True)
class McpTool:
    server: str
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool

    @property
    def qualified_name(self) -> str:
        return qualify_tool_name(self.server, self.name)


@dataclass(frozen=True)
class McpToolResult:
    text: str
    is_error: bool = False


def qualify_tool_name(server: str, tool: str) -> str:
    """Return a provider-safe, namespaced tool id (``mcp__server__tool``, <= 64 chars)."""
    name = f"{TOOL_PREFIX}{_NAME_SAFE.sub('_', server)}__{_NAME_SAFE.sub('_', tool)}"
    return name[:64]


def scrub_environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Child env = parent env minus secret-looking variables, plus explicit overrides."""
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
    env.update({str(k): str(v) for k, v in (extra or {}).items()})
    return env


def parse_mcp_config(data: Any) -> dict[str, McpServerConfig]:
    """Validate and normalize a parsed ``mcp.json`` document."""
    if not isinstance(data, dict):
        raise McpError("mcp.json must contain a JSON object.")
    servers = data.get("mcpServers", data.get("servers", {}))
    if not isinstance(servers, dict):
        raise McpError("'mcpServers' must be an object mapping server names to definitions.")
    parsed: dict[str, McpServerConfig] = {}
    for name, spec in servers.items():
        if not isinstance(spec, dict) or not isinstance(spec.get("command"), str) or not spec["command"].strip():
            raise McpError(f"MCP server '{name}' needs a non-empty string 'command'.")
        args = spec.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, (str, int, float)) for a in args):
            raise McpError(f"MCP server '{name}': 'args' must be a list of strings.")
        env = spec.get("env", {})
        if not isinstance(env, dict):
            raise McpError(f"MCP server '{name}': 'env' must be an object.")
        parsed[str(name)] = McpServerConfig(
            name=str(name),
            command=spec["command"].strip(),
            args=tuple(str(a) for a in args),
            env={str(k): str(v) for k, v in env.items()},
            cwd=str(spec.get("cwd", "") or ""),
        )
    return parsed


def config_path(workspace_root: Path) -> Path:
    return Path(workspace_root) / ".riftshell" / "mcp.json"


def load_mcp_config(workspace_root: Path) -> dict[str, McpServerConfig]:
    """Load workspace MCP servers. Missing file -> empty; malformed file -> McpError."""
    path = config_path(workspace_root)
    try:
        if not path.is_file():
            return {}
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        return parse_mcp_config(json.loads(raw))
    except json.JSONDecodeError as exc:
        raise McpError(f"Invalid JSON in {path}: {exc}") from exc


class McpClient:
    """One connection to one MCP stdio server."""

    def __init__(self, config: McpServerConfig, *, workspace_root: Path | None = None) -> None:
        self.config = config
        self.workspace_root = Path(workspace_root) if workspace_root else Path.cwd()
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.stderr_tail: list[str] = []
        self._proc: subprocess.Popen | None = None
        self._job: ProcessJob | None = None
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._next_id = 1
        self._closed = False
        self._dead_reason = ""

    @property
    def connected(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and not self._closed

    def start(self, timeout: float = DEFAULT_CONNECT_TIMEOUT) -> None:
        if self.connected:
            return
        exe = shutil.which(self.config.command)
        if exe is None:
            raise McpError(f"Command '{self.config.command}' for MCP server '{self.config.name}' was not found on PATH.")
        cwd = self.config.cwd or str(self.workspace_root)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                [exe, *self.config.args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=scrub_environment(self.config.env),
                creationflags=flags,
            )
        except OSError as exc:
            raise McpError(f"Could not launch MCP server '{self.config.name}': {exc}") from exc
        self._closed = False
        self._dead_reason = ""
        self._job = ProcessJob()
        if self._job.available:
            self._job.assign(self._proc.pid)
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name=f"mcp-{self.config.name}")
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._drain_stderr, daemon=True, name=f"mcp-{self.config.name}-err")
        self._stderr_reader.start()
        try:
            result = self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "riftshell-orbit", "version": __version__},
                },
                timeout=timeout,
            )
            self.server_info = dict(result.get("serverInfo") or {})
            self.capabilities = dict(result.get("capabilities") or {})
            self.notify("notifications/initialized")
        except Exception:
            self.close()
            raise

    # ---- transport -------------------------------------------------------
    def _send(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise McpError(self._dead_reason or f"MCP server '{self.config.name}' is not running.")
        data = (json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise McpError(f"Write to MCP server '{self.config.name}' failed: {exc}") from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = DEFAULT_CALL_TIMEOUT) -> dict[str, Any]:
        event = threading.Event()
        slot: dict[str, Any] = {}
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = (event, slot)
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send(msg)
            if not event.wait(timeout):
                try:
                    self.notify("notifications/cancelled", {"requestId": req_id, "reason": "client timeout"})
                except McpError:
                    pass
                raise McpError(f"MCP '{method}' on '{self.config.name}' timed out after {timeout:g}s.")
        finally:
            with self._pending_lock:
                self._pending.pop(req_id, None)
        if "error" in slot:
            err = slot["error"] or {}
            raise McpError(f"MCP error {err.get('code', '?')}: {err.get('message', 'unknown error')}")
        result = slot.get("result")
        return result if isinstance(result, dict) else {}

    def _read_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        try:
            while True:
                line = proc.stdout.readline(MAX_LINE_BYTES)
                if not line:
                    break
                if len(line) >= MAX_LINE_BYTES and not line.endswith(b"\n"):
                    self._dead_reason = "MCP server sent an oversized message."
                    break
                try:
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue  # non-protocol noise on stdout is ignored
                if isinstance(msg, dict):
                    self._dispatch(msg)
        except (OSError, ValueError):
            pass
        finally:
            if not self._dead_reason:
                self._dead_reason = f"MCP server '{self.config.name}' exited."
            self._fail_all_pending()

    def _dispatch(self, msg: dict[str, Any]) -> None:
        if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
            with self._pending_lock:
                waiter = self._pending.get(msg["id"]) if isinstance(msg["id"], int) else None
            if waiter is not None:
                event, slot = waiter
                slot.update({k: msg[k] for k in ("result", "error") if k in msg})
                event.set()
            return
        if "method" in msg and "id" in msg:
            # Server-initiated request: we advertise no client capabilities.
            if msg["method"] == "ping":
                reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
            else:
                reply = {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32601, "message": "Method not supported by RiftShell client"},
                }
            try:
                self._send(reply)
            except McpError:
                pass

    def _fail_all_pending(self) -> None:
        with self._pending_lock:
            waiters = list(self._pending.values())
        for event, slot in waiters:
            slot.setdefault("error", {"code": -32000, "message": self._dead_reason})
            event.set()

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for raw in iter(proc.stderr.readline, b""):
                self.stderr_tail.append(raw.decode("utf-8", errors="replace").rstrip())
                del self.stderr_tail[:-20]
        except (OSError, ValueError):
            pass

    # ---- MCP operations --------------------------------------------------
    def list_tools(self, timeout: float = DEFAULT_CONNECT_TIMEOUT) -> list[McpTool]:
        tools: list[McpTool] = []
        cursor: str | None = None
        for _ in range(20):  # bounded pagination
            params = {"cursor": cursor} if cursor else None
            result = self.request("tools/list", params, timeout=timeout)
            for raw in result.get("tools", []) or []:
                if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
                    continue
                annotations = raw.get("annotations") or {}
                schema = raw.get("inputSchema")
                tools.append(
                    McpTool(
                        server=self.config.name,
                        name=raw["name"],
                        description=str(raw.get("description") or raw.get("title") or "")[:600],
                        input_schema=schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
                        read_only=bool(isinstance(annotations, dict) and annotations.get("readOnlyHint") is True),
                    )
                )
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, timeout: float = DEFAULT_CALL_TIMEOUT) -> McpToolResult:
        result = self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
        parts: list[str] = []
        for item in result.get("content", []) or []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, dict):
                parts.append(f"[{item.get('type', 'binary')} content omitted]")
        text = "\n".join(parts).strip()
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + "\n... (MCP result truncated)"
        return McpToolResult(text=text, is_error=bool(result.get("isError")))

    def close(self) -> None:
        if self._closed and self._proc is None:
            return
        self._closed = True
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                if self._job is not None and self._job.available:
                    self._job.terminate()
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass
        if self._job is not None:
            self._job.close()
            self._job = None
        self._dead_reason = self._dead_reason or "closed"
        self._fail_all_pending()


class McpRegistry:
    """Lazily-connected set of MCP servers for one workspace."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = Path(workspace_root).resolve(strict=False)
        self._lock = threading.RLock()
        self._clients: dict[str, McpClient] = {}
        self._tools: dict[str, list[McpTool]] = {}
        self.errors: dict[str, str] = {}

    def configs(self) -> dict[str, McpServerConfig]:
        return load_mcp_config(self.workspace_root)

    def connect(self, name: str) -> McpClient:
        with self._lock:
            client = self._clients.get(name)
            if client is not None and client.connected:
                return client
            configs = self.configs()
            if name not in configs:
                raise McpError(f"No MCP server named '{name}' in {config_path(self.workspace_root)}.")
            client = McpClient(configs[name], workspace_root=self.workspace_root)
            try:
                client.start()
                self._tools[name] = client.list_tools()
            except McpError as exc:
                self.errors[name] = str(exc)
                self._clients.pop(name, None)
                raise
            self.errors.pop(name, None)
            self._clients[name] = client
            return client

    def tools(self, name: str) -> list[McpTool]:
        self.connect(name)
        return list(self._tools.get(name, []))

    def agent_tool_specs(self) -> tuple[ToolSpec, ...]:
        """Read-only (``readOnlyHint``) tools from all reachable servers as provider tool specs."""
        specs: list[ToolSpec] = []
        try:
            names = list(self.configs())
        except McpError:
            return ()
        for server in names:
            if server in self.errors:
                continue  # don't re-spawn a failing server on every agent turn; /mcp retries explicitly
            try:
                tools = self.tools(server)
            except McpError:
                continue
            for tool in tools:
                if not tool.read_only:
                    continue
                specs.append(
                    ToolSpec(
                        name=tool.qualified_name,
                        description=f"[MCP:{server}] {tool.description}".strip(),
                        parameters=tool.input_schema,
                    )
                )
        return tuple(specs)

    def resolve(self, qualified: str) -> tuple[str, McpTool] | None:
        with self._lock:
            for server, tools in self._tools.items():
                for tool in tools:
                    if tool.qualified_name == qualified:
                        return server, tool
        return None

    def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None, *, allow_mutating: bool = False) -> McpToolResult:
        client = self.connect(server)
        known = next((t for t in self._tools.get(server, []) if t.name == tool), None)
        if known is None:
            raise McpError(f"MCP server '{server}' has no tool '{tool}'.")
        if not known.read_only and not allow_mutating:
            raise McpError(f"MCP tool '{server}/{tool}' is not marked read-only; explicit user approval is required.")
        return client.call_tool(tool, arguments)

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._tools.clear()
        for client in clients:
            client.close()

    def status(self) -> dict[str, dict[str, Any]]:
        report: dict[str, dict[str, Any]] = {}
        for name, cfg in self.configs().items():
            client = self._clients.get(name)
            report[name] = {
                "command": " ".join([cfg.command, *cfg.args]),
                "connected": bool(client and client.connected),
                "tools": len(self._tools.get(name, [])),
                "error": self.errors.get(name, ""),
            }
        return report


_REGISTRIES: dict[str, McpRegistry] = {}
_REGISTRIES_LOCK = threading.Lock()


def get_registry(workspace_root: Path | str) -> McpRegistry:
    """Process-wide registry per workspace (servers are reused across agent turns)."""
    key = os.path.normcase(str(Path(workspace_root).resolve(strict=False)))
    with _REGISTRIES_LOCK:
        reg = _REGISTRIES.get(key)
        if reg is None:
            reg = McpRegistry(Path(workspace_root))
            _REGISTRIES[key] = reg
        return reg


def close_all_registries() -> None:
    with _REGISTRIES_LOCK:
        registries = list(_REGISTRIES.values())
        _REGISTRIES.clear()
    for reg in registries:
        reg.close_all()


atexit.register(close_all_registries)
