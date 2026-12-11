"""temp_monitor/web_server.py - Local loopback HTTP + SSE server for the temporary Web Control Panel.

Serves the vanilla HTML/CSS/JS control panel and in-memory `report.pdf` downloads
directly over http://127.0.0.1:<port> without writing any report files to disk.
"""
from __future__ import annotations

import json
import queue
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from temp_monitor.collector import MONITOR, TelemetryMonitor

_WEB_DIR = Path(__file__).resolve().parent / "web"


class _SSEBroker:
    """Broadcasts TelemetryMonitor events to connected browser SSE streams."""

    def __init__(self, monitor: TelemetryMonitor) -> None:
        self._lock = threading.Lock()
        self._clients: set[queue.Queue[str]] = set()
        self._unsubscribe = monitor.subscribe(self._on_event)

    def _on_event(self, event_type: str, payload: dict[str, Any]) -> None:
        try:
            body = json.dumps(payload, ensure_ascii=False, default=str)
        except Exception:
            return
        frame = f"event: {event_type}\ndata: {body}\n\n"
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(frame)
            except queue.Full:
                pass

    def register(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=256)
        with self._lock:
            self._clients.add(q)
        return q

    def unregister(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._clients.discard(q)

    def close(self) -> None:
        self._unsubscribe()
        with self._lock:
            for q in list(self._clients):
                try:
                    q.put_nowait("")
                except queue.Full:
                    pass
            self._clients.clear()


class MonitorWebServer:
    """Self-contained daemon HTTP server for the temporary Orbit diagnostic control panel."""

    def __init__(self, monitor: TelemetryMonitor = MONITOR, *, host: str = "127.0.0.1", port: int = 8765) -> None:
        self.monitor = monitor
        self.host = host
        self.preferred_port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._broker: _SSEBroker | None = None
        self._lock = threading.Lock()

    @property
    def url(self) -> str:
        with self._lock:
            if self._server is None:
                return ""
            host, port = self._server.server_address[:2]
            return f"http://{host}:{port}"

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._server is not None and self._thread is not None and self._thread.is_alive()

    def start(self) -> str:
        with self._lock:
            if self._server is not None and self._thread is not None and self._thread.is_alive():
                host, port = self._server.server_address[:2]
                return f"http://{host}:{port}"

            broker = _SSEBroker(self.monitor)
            monitor_ref = self.monitor

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    # Keep RiftShell stdout/stderr completely quiet
                    return

                def _send_bytes(
                    self,
                    data: bytes,
                    content_type: str,
                    *,
                    status: int = HTTPStatus.OK,
                    extra_headers: dict[str, str] | None = None,
                ) -> None:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    if extra_headers:
                        for k, v in extra_headers.items():
                            self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(data)

                def _send_json(self, obj: Any, *, status: int = HTTPStatus.OK, download_name: str = "") -> None:
                    data = json.dumps(obj, ensure_ascii=False, indent=2, default=str).encode("utf-8")
                    extra = {"Content-Disposition": f'attachment; filename="{download_name}"'} if download_name else None
                    self._send_bytes(data, "application/json; charset=utf-8", status=status, extra_headers=extra)

                def _serve_static(self, filename: str, content_type: str) -> None:
                    path = (_WEB_DIR / filename).resolve()
                    if not path.is_file() or _WEB_DIR.resolve() not in path.parents:
                        self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(path.read_bytes(), content_type)

                def _serve_pdf(self, run_id: str | None) -> None:
                    pdf_bytes, resolved_id = monitor_ref.get_report_pdf(run_id)
                    if pdf_bytes is None:
                        self._send_json({"error": "No Orbit run recorded yet."}, status=HTTPStatus.NOT_FOUND)
                        return
                    filename = f"report-{resolved_id}.pdf" if run_id else "report.pdf"
                    self._send_bytes(
                        pdf_bytes,
                        "application/pdf",
                        extra_headers={
                            "Content-Disposition": f'attachment; filename="{filename}"',
                        },
                    )

                def do_GET(self) -> None:  # noqa: N802
                    parsed = urlparse(self.path)
                    path = parsed.path

                    if path in {"/", "/index.html"}:
                        self._serve_static("index.html", "text/html; charset=utf-8")
                        return
                    if path == "/static/styles.css":
                        self._serve_static("styles.css", "text/css; charset=utf-8")
                        return
                    if path == "/static/app.js":
                        self._serve_static("app.js", "application/javascript; charset=utf-8")
                        return
                    if path == "/api/state":
                        self._send_json(monitor_ref.get_state_snapshot())
                        return
                    if path == "/api/report.pdf":
                        self._serve_pdf(None)
                        return
                    if path.startswith("/api/runs/"):
                        rest = path[len("/api/runs/") :]
                        if rest.endswith("/report.pdf"):
                            rid = unquote(rest[: -len("/report.pdf")].strip("/"))
                            self._serve_pdf(rid or None)
                            return
                        if rest.endswith("/report.json"):
                            rid = unquote(rest[: -len("/report.json")].strip("/"))
                            snap = monitor_ref.get_run_snapshot(rid or None)
                            if snap is None:
                                self._send_json({"error": "Run not found."}, status=HTTPStatus.NOT_FOUND)
                                return
                            self._send_json(snap, download_name=f"report-{snap['run_id']}.json")
                            return
                        rid = unquote(rest.strip("/"))
                        snap = monitor_ref.get_run_snapshot(rid or None)
                        if snap is None:
                            self._send_json({"error": "Run not found."}, status=HTTPStatus.NOT_FOUND)
                            return
                        self._send_json(snap)
                        return
                    if path == "/api/events":
                        self._handle_sse()
                        return

                    self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=HTTPStatus.NOT_FOUND)

                def do_POST(self) -> None:  # noqa: N802
                    parsed = urlparse(self.path)
                    if parsed.path == "/api/clear":
                        monitor_ref.reset()
                        self._send_json({"ok": True})
                        return
                    self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=HTTPStatus.NOT_FOUND)

                def _handle_sse(self) -> None:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()

                    q = broker.register()
                    try:
                        # Immediately push full initial snapshot
                        init_data = json.dumps(monitor_ref.get_state_snapshot(), ensure_ascii=False, default=str)
                        self.wfile.write(f"event: init\ndata: {init_data}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        while True:
                            try:
                                frame = q.get(timeout=15.0)
                            except queue.Empty:
                                self.wfile.write(b": heartbeat\n\n")
                                self.wfile.flush()
                                continue
                            if not frame:
                                break
                            self.wfile.write(frame.encode("utf-8"))
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        pass
                    finally:
                        broker.unregister(q)

            class _ReusableServer(ThreadingHTTPServer):
                allow_reuse_address = True
                daemon_threads = True

            try:
                server = _ReusableServer((self.host, self.preferred_port), _Handler)
            except OSError:
                server = _ReusableServer((self.host, 0), _Handler)

            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.25},
                name="RiftShellTempMonitorWeb",
                daemon=True,
            )
            thread.start()
            self._server = server
            self._thread = thread
            self._broker = broker
            host, port = server.server_address[:2]
            return f"http://{host}:{port}"

    def stop(self) -> None:
        with self._lock:
            server = self._server
            broker = self._broker
            thread = self._thread
            self._server = None
            self._broker = None
            self._thread = None
        if broker is not None:
            broker.close()
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def open_in_browser(self) -> str:
        url = self.start()
        try:
            webbrowser.open(url)
        except Exception:
            pass
        return url


WEB_SERVER = MonitorWebServer(MONITOR)
