from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import errno
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import socket
import socketserver
import sys
import threading
from typing import Any, Callable
from urllib.parse import urlsplit

from .storage import BearerTokenStore, ProjectAuditLog


DEFAULT_MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
DEFAULT_SOCKET_TIMEOUT_SECONDS = 60.0
DEFAULT_HTTP_BACKLOG = 128
DEFAULT_AUTO_PORT_SPAN = 100
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def is_loopback_host(host: str) -> bool:
    return host.strip().lower() in LOOPBACK_HOSTS


def _extract_auth_token(auth_header: str | None, api_key_header: str | None) -> str | None:
    if auth_header:
        parts = auth_header.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            token = parts[1].strip()
            if token:
                return token
    if api_key_header:
        token = api_key_header.strip()
        if token:
            return token
    return None


def _wants_sse_only(accept_header: str | None) -> bool:
    if not accept_header:
        return False
    lower = accept_header.lower()
    return "text/event-stream" in lower and "application/json" not in lower and "*/*" not in lower


def _is_address_in_use(error: OSError) -> bool:
    winerr = getattr(error, "winerror", None)
    if winerr in (10048, 10013):
        return True
    return error.errno in (errno.EADDRINUSE,)


@dataclass
class HttpServerConfig:
    host: str = "127.0.0.1"
    port: int = 8787
    require_auth: bool = True
    allowed_origins: set[str] = field(default_factory=set)
    server_name: str = "remote-exec-mcp"
    server_version: str = "2.0.0"
    instance_id: str = "default"
    max_workers: int = 32
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BODY_BYTES
    socket_timeout: float = DEFAULT_SOCKET_TIMEOUT_SECONDS


class SessionRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: set[str] = set()
        self._closed: set[str] = set()

    def create(self) -> str:
        session_key = secrets.token_hex(16)
        with self._lock:
            self._active.add(session_key)
        return session_key

    def is_closed(self, session_key: str) -> bool:
        with self._lock:
            return session_key in self._closed

    def close(self, session_key: str) -> bool:
        with self._lock:
            existed = session_key in self._active
            self._active.discard(session_key)
            self._closed.add(session_key)
            return existed


class RemoteExecHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"
    request_queue_size = DEFAULT_HTTP_BACKLOG

    def __init__(
        self,
        config: HttpServerConfig,
        *,
        token_store: BearerTokenStore,
        audit_log: ProjectAuditLog,
        dispatch_message: Callable[[Any, str, str], tuple[dict[str, Any] | None, bool]],
    ) -> None:
        if not config.require_auth and not is_loopback_host(config.host):
            raise ValueError(
                "remote-exec: --no-auth is only permitted on loopback hosts (127.0.0.1, ::1, localhost)"
            )
        self.config = config
        self.token_store = token_store
        self.audit_log = audit_log
        self.dispatch_message = dispatch_message
        self.sessions = SessionRegistry()
        self._active_requests = 0
        self._active_lock = threading.Lock()
        self.batch_executor = ThreadPoolExecutor(
            max_workers=max(2, min(int(config.max_workers), 256)),
            thread_name_prefix="remote-exec-http-batch",
        )
        super().__init__((config.host, config.port), _McpRequestHandler)

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        socketserver.TCPServer.server_bind(self)
        bound_host, bound_port = self.server_address[:2]
        self.server_name = bound_host
        self.server_port = bound_port

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self.batch_executor.shutdown(wait=False, cancel_futures=True)

    def track_request_start(self) -> None:
        with self._active_lock:
            self._active_requests += 1

    def track_request_end(self) -> None:
        with self._active_lock:
            self._active_requests = max(0, self._active_requests - 1)

    @property
    def active_requests(self) -> int:
        with self._active_lock:
            return self._active_requests


def bind_http_server(
    config: HttpServerConfig,
    *,
    token_store: BearerTokenStore,
    audit_log: ProjectAuditLog,
    dispatch_message: Callable[[Any, str, str], tuple[dict[str, Any] | None, bool]],
    auto_port: bool = False,
    auto_port_span: int = DEFAULT_AUTO_PORT_SPAN,
) -> tuple[RemoteExecHttpServer, int, int | None]:
    requested_port = int(config.port)
    if requested_port == 0 or not auto_port:
        server = RemoteExecHttpServer(
            config,
            token_store=token_store,
            audit_log=audit_log,
            dispatch_message=dispatch_message,
        )
        bound_port = server.server_address[1]
        return server, bound_port, None

    last_error: OSError | None = None
    max_port = min(65535, requested_port + max(1, int(auto_port_span)))
    for candidate_port in range(requested_port, max_port + 1):
        candidate_config = HttpServerConfig(
            host=config.host,
            port=candidate_port,
            require_auth=config.require_auth,
            allowed_origins=set(config.allowed_origins),
            server_name=config.server_name,
            server_version=config.server_version,
            instance_id=config.instance_id,
            max_workers=config.max_workers,
            max_request_bytes=config.max_request_bytes,
            socket_timeout=config.socket_timeout,
        )
        try:
            server = RemoteExecHttpServer(
                candidate_config,
                token_store=token_store,
                audit_log=audit_log,
                dispatch_message=dispatch_message,
            )
            bound_port = server.server_address[1]
            fallback_from = requested_port if bound_port != requested_port else None
            return server, bound_port, fallback_from
        except OSError as problem:
            if _is_address_in_use(problem):
                last_error = problem
                continue
            raise

    raise OSError(
        f"remote-exec: no free port found in range {requested_port}-{max_port} on {config.host}"
    ) from last_error


class _McpRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: RemoteExecHttpServer

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.settimeout(self.server.config.socket_timeout)
        except OSError:
            pass

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _client_address_text(self) -> str:
        host, port = self.client_address[:2]
        return f"{host}:{port}"

    def _route_path(self) -> str:
        raw = urlsplit(self.path).path
        if len(raw) > 1 and raw.endswith("/"):
            return raw.rstrip("/")
        return raw

    def _origin_is_allowed(self, origin: str | None) -> bool:
        if not origin:
            return True
        if "*" in self.server.config.allowed_origins or origin in self.server.config.allowed_origins:
            return True
        parsed = urlsplit(origin)
        if not parsed.hostname:
            return False
        host_header = (self.headers.get("Host") or "").strip().lower()
        origin_host = parsed.netloc.lower()
        if host_header and origin_host == host_header:
            return True
        return False

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str | None = None,
        extra_headers: dict[str, str] | None = None,
        close_connection: bool = False,
    ) -> None:
        if close_connection:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        if close_connection:
            self.send_header("Connection", "close")
        if content_type is not None:
            self.send_header("Content-Type", content_type)
        if status != HTTPStatus.NO_CONTENT:
            self.send_header("Content-Length", str(len(body)))
        origin = self.headers.get("Origin")
        if origin and ("*" in self.server.config.allowed_origins or origin in self.server.config.allowed_origins):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, MCP-Protocol-Version")
        if extra_headers:
            for header_name, header_value in extra_headers.items():
                self.send_header(header_name, header_value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
        close_connection: bool = False,
    ) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            encoded,
            content_type="application/json; charset=utf-8",
            extra_headers=extra_headers,
            close_connection=close_connection,
        )

    def _send_sse_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        encoded = f"event: message\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        self._send_bytes(
            status,
            encoded,
            content_type="text/event-stream; charset=utf-8",
            extra_headers=extra_headers,
        )

    def _check_origin_and_auth(self, method: str) -> bool:
        origin = self.headers.get("Origin")
        if not self._origin_is_allowed(origin):
            self.server.audit_log.record_event(
                event_kind="origin_rejected",
                transport="http",
                client_address=self._client_address_text(),
                ok=False,
                summary={"method": method, "path": self._route_path(), "origin": origin},
                error_message="Origin not allowed",
            )
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "remote-exec: Origin header rejected"},
                close_connection=True,
            )
            return False

        if not self.server.config.require_auth:
            return True

        candidate = _extract_auth_token(self.headers.get("Authorization"), self.headers.get("X-API-Key"))
        if not candidate or not self.server.token_store.verify(candidate):
            self.server.audit_log.record_event(
                event_kind="auth_failed",
                transport="http",
                client_address=self._client_address_text(),
                ok=False,
                summary={"method": method, "path": self._route_path()},
                error_message="Missing or invalid Bearer token",
            )
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "remote-exec: Authorization: Bearer <token> (or X-API-Key) is required"},
                extra_headers={"WWW-Authenticate": 'Bearer realm="remote-exec-mcp"'},
                close_connection=True,
            )
            return False
        return True

    def _read_chunked_body(self, max_bytes: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = self.rfile.readline(4096)
            if not size_line:
                raise ValueError("Truncated chunked request body")
            size_token = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_token, 16)
            except ValueError as problem:
                raise ValueError("Invalid chunk size in Transfer-Encoding: chunked") from problem
            if chunk_size < 0:
                raise ValueError("Negative chunk size")
            if chunk_size == 0:
                while True:
                    trailer = self.rfile.readline(4096)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            total += chunk_size
            if total > max_bytes:
                raise OverflowError(f"Request body exceeds {max_bytes} bytes limit")
            data = self.rfile.read(chunk_size)
            if len(data) != chunk_size:
                raise ValueError("Truncated chunk data")
            chunks.append(data)
            crlf = self.rfile.readline(4)
            if crlf not in (b"\r\n", b"\n"):
                raise ValueError("Missing CRLF terminator after chunk")
        return b"".join(chunks)

    def _read_request_body(self) -> tuple[bytes | None, int | None, str | None]:
        max_bytes = self.server.config.max_request_bytes
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            try:
                return self._read_chunked_body(max_bytes), None, None
            except OverflowError as problem:
                return None, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(problem)
            except ValueError as problem:
                return None, HTTPStatus.BAD_REQUEST, str(problem)

        content_length_raw = self.headers.get("Content-Length")
        if content_length_raw is None:
            return None, HTTPStatus.LENGTH_REQUIRED, "Content-Length header or Transfer-Encoding: chunked is required"
        try:
            content_length = int(content_length_raw)
        except ValueError:
            return None, HTTPStatus.BAD_REQUEST, "Invalid Content-Length"
        if content_length < 0 or content_length > max_bytes:
            return None, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"Request body exceeds {max_bytes} bytes limit"
        return self.rfile.read(content_length), None, None

    def do_OPTIONS(self) -> None:
        origin = self.headers.get("Origin")
        if origin and self._origin_is_allowed(origin):
            self._send_bytes(
                HTTPStatus.NO_CONTENT,
                b"",
                extra_headers={
                    "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                    "Access-Control-Allow-Headers": (
                        "Authorization, X-API-Key, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version"
                    ),
                    "Access-Control-Expose-Headers": "Mcp-Session-Id, MCP-Protocol-Version",
                },
            )
            return
        self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "remote-exec: CORS origin not allowed"})

    def do_GET(self) -> None:
        route = self._route_path()
        if route == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "server": self.server.config.server_name,
                    "version": self.server.config.server_version,
                    "instance_id": self.server.config.instance_id,
                    "port": self.server.server_address[1],
                    "transport": "streamable-http",
                    "auth_required": self.server.config.require_auth,
                    "active_requests": self.server.active_requests,
                },
            )
            return
        if route == "/mcp":
            if not self._check_origin_and_auth("GET"):
                return
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "error": "remote-exec: GET /mcp SSE streams are not enabled; use POST /mcp"},
                extra_headers={"Allow": "POST, DELETE, OPTIONS"},
            )
            return
        self._send_json(
            HTTPStatus.NOT_FOUND,
            {"ok": False, "error": f"remote-exec: unknown route '{route}'; use POST /mcp or GET /health"},
        )

    def do_DELETE(self) -> None:
        route = self._route_path()
        if route != "/mcp":
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": f"remote-exec: unknown route '{route}'; use /mcp"},
            )
            return
        if not self._check_origin_and_auth("DELETE"):
            return
        session_key = (self.headers.get("Mcp-Session-Id") or "").strip()
        if session_key:
            self.server.sessions.close(session_key)
        self._send_bytes(HTTPStatus.NO_CONTENT, b"")

    def do_POST(self) -> None:
        route = self._route_path()
        if route != "/mcp":
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": f"remote-exec: unknown route '{route}'; use POST /mcp"},
                close_connection=True,
            )
            return
        if not self._check_origin_and_auth("POST"):
            return

        session_key = (self.headers.get("Mcp-Session-Id") or "").strip()
        if session_key and self.server.sessions.is_closed(session_key):
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "error": "remote-exec: MCP session was terminated; send initialize again"},
                close_connection=True,
            )
            return

        raw_body, err_status, err_msg = self._read_request_body()
        if err_status is not None or raw_body is None:
            self._send_json(
                err_status or HTTPStatus.BAD_REQUEST,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": err_msg or "Invalid request body"}},
                close_connection=True,
            )
            return

        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error: invalid JSON"}},
            )
            return

        client_addr = self._client_address_text()
        extra_headers: dict[str, str] = {}

        self.server.track_request_start()
        try:
            if isinstance(parsed, list):
                if not parsed:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Empty JSON-RPC batch"}},
                    )
                    return

                if len(parsed) == 1:
                    batch_outcomes = [self.server.dispatch_message(parsed[0], "http", client_addr)]
                else:
                    futures = [
                        self.server.batch_executor.submit(self.server.dispatch_message, entry, "http", client_addr)
                        for entry in parsed
                    ]
                    batch_outcomes = [fut.result() for fut in futures]

                responses: list[dict[str, Any]] = []
                for reply, initialized in batch_outcomes:
                    if initialized and "Mcp-Session-Id" not in extra_headers:
                        extra_headers["Mcp-Session-Id"] = self.server.sessions.create()
                    if reply is not None:
                        responses.append(reply)
                if not responses:
                    self._send_bytes(HTTPStatus.ACCEPTED, b"", extra_headers=extra_headers)
                    return
                response_payload: Any = responses
            else:
                reply, initialized = self.server.dispatch_message(parsed, "http", client_addr)
                if initialized:
                    extra_headers["Mcp-Session-Id"] = self.server.sessions.create()
                if reply is None:
                    self._send_bytes(HTTPStatus.ACCEPTED, b"", extra_headers=extra_headers)
                    return
                response_payload = reply
        finally:
            self.server.track_request_end()

        if _wants_sse_only(self.headers.get("Accept")):
            self._send_sse_json(HTTPStatus.OK, response_payload, extra_headers=extra_headers)
        else:
            self._send_json(HTTPStatus.OK, response_payload, extra_headers=extra_headers)
