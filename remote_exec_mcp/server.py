from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
import ctypes
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

from . import __version__
from .exec_engine import (
    CREATE_NO_WINDOW,
    DEFAULT_MAX_WORKERS,
    ExecutionEngine,
    terminate_process_tree,
)
from .http_transport import (
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    HttpServerConfig,
    bind_http_server,
    is_loopback_host,
)
from .storage import (
    BearerTokenStore,
    InstanceRegistry,
    PROJECT_CONFIG_FILENAME,
    ProjectAuditLog,
    detect_project_root,
    ensure_runtime_directory,
    load_project_config,
    redact_environment_keys,
    resolve_global_registry_dir,
    resolve_project_logs_dir,
    sanitize_slug,
    utc_now_iso,
)


SERVER_NAME = "remote-exec-mcp"
SERVER_VERSION = __version__
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8787
TRYCLOUDFLARE_PATTERN = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


_SINGLE_COMMAND_PROPERTIES: dict[str, Any] = {
    "command": {"type": "string", "description": "Shell command line to run (mutually exclusive with executable)."},
    "executable": {"type": "string", "description": "Executable name or path for direct spawn without a shell."},
    "arguments": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Arguments passed to 'executable' in direct mode.",
    },
    "shell": {
        "type": "string",
        "enum": ["auto", "pwsh", "powershell", "cmd", "bash", "sh", "zsh", "direct"],
        "description": "Shell to use ('auto' picks best available OS shell; 'direct' with 'executable').",
    },
    "working_directory": {
        "type": "string",
        "description": "Working folder (absolute or relative to the project root; defaults to project root).",
    },
    "environment": {
        "type": "object",
        "additionalProperties": {"type": "string"},
        "description": "Extra environment variables for the child process (values are never logged).",
    },
    "stdin_text": {
        "type": "string",
        "description": "Optional UTF-8 text piped to standard input (never logged).",
    },
    "encoding": {
        "type": "string",
        "default": "utf-8",
        "description": "Text encoding used to decode stdout/stderr (default: utf-8).",
    },
    "timeout_seconds": {
        "type": "number",
        "minimum": 0.1,
        "maximum": 86400,
        "default": 60,
        "description": "Maximum execution duration before terminating the process tree.",
    },
    "max_output_bytes": {
        "type": "integer",
        "minimum": 256,
        "maximum": 4194304,
        "default": 65536,
        "description": "Maximum bytes retained per stdout/stderr stream.",
    },
}


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "remote_host_status",
        "description": (
            "Return status of this host and server instance: instance_id, hostname, OS, username, project root, "
            "logs directory, available shells, active sync/background command counts, concurrency limits, and uptime."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "run_command",
        "description": (
            "Execute a command synchronously without blocking other concurrent requests. Returns exit code, stdout, "
            "stderr, PID, and duration. Pass either 'command' (shell execution) OR 'executable' + optional 'arguments' "
            "(direct no-shell spawn). Supports optional 'stdin_text'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": dict(_SINGLE_COMMAND_PROPERTIES),
            "additionalProperties": False,
        },
    },
    {
        "name": "run_commands_parallel",
        "description": (
            "Execute up to 64 commands concurrently in a single call using the server's worker pool, returning "
            "ordered per-command results and aggregate counts without blocking other MCP requests."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "commands": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 64,
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string", "description": "Short label for this command item."},
                            **_SINGLE_COMMAND_PROPERTIES,
                        },
                        "additionalProperties": False,
                    },
                    "description": "Array of command specifications to run in parallel.",
                },
                "max_parallel": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 64,
                    "description": "Optional concurrency cap for this batch (defaults to server concurrency limit).",
                },
                "fail_fast": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, stop launching remaining queued commands once any item fails.",
                },
                "working_directory": {
                    "type": "string",
                    "description": "Optional default working directory applied to items that omit working_directory.",
                },
            },
            "required": ["commands"],
            "additionalProperties": False,
        },
    },
    {
        "name": "start_background_command",
        "description": (
            "Start a long-running command in the background (builds, servers, watchers). "
            "Streams stdout/stderr to files under the project logs directory and returns a job_key immediately."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command line to run."},
                "executable": {"type": "string", "description": "Executable name or path for direct spawn."},
                "arguments": {"type": "array", "items": {"type": "string"}},
                "shell": {"type": "string", "enum": ["auto", "pwsh", "powershell", "cmd", "bash", "sh", "zsh", "direct"]},
                "working_directory": {"type": "string"},
                "environment": {"type": "object", "additionalProperties": {"type": "string"}},
                "stdin_text": {"type": "string", "description": "Optional UTF-8 text piped to stdin on start."},
                "label": {"type": "string", "description": "Short human-readable label for the job."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_background_command",
        "description": (
            "Inspect a tracked background command's status, exit code, PID, and recent stdout/stderr tail. "
            "Optional 'wait_seconds' waits up to 60s for exit without blocking other requests."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_key": {"type": "string", "description": "The job_key returned by start_background_command."},
                "tail_bytes": {
                    "type": "integer",
                    "minimum": 256,
                    "maximum": 1048576,
                    "default": 16384,
                    "description": "Maximum trailing bytes to read from stdout.log and stderr.log.",
                },
                "wait_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 60,
                    "default": 0,
                    "description": "Optional long-poll duration in seconds to wait for job completion.",
                },
                "encoding": {"type": "string", "default": "utf-8"},
            },
            "required": ["job_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_background_commands",
        "description": "List tracked background commands started during this server instance.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_finished": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "stop_background_command",
        "description": "Stop a running background command (and optionally its entire child process tree).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_key": {"type": "string", "description": "The job_key returned by start_background_command."},
                "force": {"type": "boolean", "default": False, "description": "Force-kill immediately instead of polite terminate."},
                "kill_tree": {"type": "boolean", "default": True, "description": "Terminate child processes as well."},
            },
            "required": ["job_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "launch_application",
        "description": (
            "Launch a desktop application, executable, script, shortcut, folder, or URL detached "
            "so it remains open independently of the MCP server."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "App name on PATH, full/relative path to exe/script/file, or URL."},
                "arguments": {"type": "array", "items": {"type": "string"}, "description": "Optional launch arguments."},
                "working_directory": {"type": "string", "description": "Optional working directory."},
                "window_style": {
                    "type": "string",
                    "enum": ["normal", "minimized", "maximized", "hidden"],
                    "default": "normal",
                },
                "launch_mode": {
                    "type": "string",
                    "enum": ["process", "shell_open"],
                    "default": "process",
                    "description": "'process' spawns directly and returns PID; 'shell_open' uses OS shell associations.",
                },
                "environment": {"type": "object", "additionalProperties": {"type": "string"}},
            },
            "required": ["target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_running_processes",
        "description": "List running processes on this host with PID, name, window title, memory MB, and executable path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name_filter": {"type": "string", "description": "Optional case-insensitive substring matched against process name or window title."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "stop_process_by_pid",
        "description": "Terminate a running process by PID (refuses system PIDs and the MCP server's own PID).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process_pid": {"type": "integer", "minimum": 5},
                "force": {"type": "boolean", "default": False},
                "kill_tree": {"type": "boolean", "default": False},
            },
            "required": ["process_pid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_audit_log",
        "description": "Read the most recent execution audit records stored in this project's logs directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                "tool_filter": {"type": "string", "description": "Optional filter to a specific tool name."},
                "instance_filter": {"type": "string", "description": "Optional filter to a specific instance_id."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_instances",
        "description": "List live running remote-exec-mcp server instances for this project or across all projects on this machine.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["all", "project"],
                    "default": "all",
                    "description": "'all' shows active instances across projects; 'project' shows only this project.",
                },
            },
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES = tuple(definition["name"] for definition in TOOL_DEFINITIONS)


def _summarize_tool_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for key in (
        "command",
        "executable",
        "arguments",
        "args",
        "shell",
        "working_directory",
        "cwd",
        "timeout_seconds",
        "timeout",
        "wait_seconds",
        "label",
        "job_key",
        "target",
        "window_style",
        "launch_mode",
        "name_filter",
        "process_pid",
        "force",
        "kill_tree",
        "limit",
        "include_finished",
        "max_parallel",
        "fail_fast",
        "scope",
        "tool_filter",
        "instance_filter",
    ):
        if key in arguments:
            value = arguments[key]
            if isinstance(value, str) and len(value) > 400:
                value = value[:400] + "...<truncated>"
            summary[key] = value

    stdin_raw = arguments.get("stdin_text") if "stdin_text" in arguments else arguments.get("stdin")
    if isinstance(stdin_raw, str):
        summary["stdin_bytes"] = len(stdin_raw.encode("utf-8"))

    env_keys = redact_environment_keys(arguments.get("environment") or arguments.get("env"))
    if env_keys:
        summary["environment_keys"] = env_keys

    if tool_name == "run_commands_parallel" and isinstance(arguments.get("commands"), list):
        items = arguments["commands"]
        summary["commands_count"] = len(items)
        labels: list[str] = []
        nested_env_keys: set[str] = set()
        for idx, item in enumerate(items[:16]):
            if isinstance(item, dict):
                label = str(item.get("label") or item.get("executable") or item.get("command") or f"cmd-{idx + 1}")
                labels.append(label[:60])
                nested_env_keys.update(redact_environment_keys(item.get("environment") or item.get("env")))
        summary["command_labels"] = labels
        if nested_env_keys:
            summary["environment_keys"] = sorted(nested_env_keys)

    if not summary:
        summary["tool_name"] = tool_name
    return summary


class McpDispatcher:
    def __init__(
        self,
        engine: ExecutionEngine,
        audit_log: ProjectAuditLog,
        *,
        registry: InstanceRegistry | None = None,
    ) -> None:
        self.engine = engine
        self.audit_log = audit_log
        self.registry = registry

    def invoke_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        transport: str,
        client_address: str,
    ) -> dict[str, Any]:
        started = time.monotonic()
        summary = _summarize_tool_arguments(tool_name, arguments)
        try:
            if tool_name == "remote_host_status":
                active_instances = len(self.registry.list_active(scope="all")) if self.registry is not None else None
                report = self.engine.host_status(running_instances_count=active_instances)
            elif tool_name == "run_command":
                report = self.engine.run_command(arguments)
            elif tool_name == "run_commands_parallel":
                report = self.engine.run_commands_parallel(arguments)
            elif tool_name == "start_background_command":
                report = self.engine.start_background_command(arguments)
            elif tool_name == "get_background_command":
                report = self.engine.get_background_command(arguments)
            elif tool_name == "list_background_commands":
                report = self.engine.list_background_commands(arguments)
            elif tool_name == "stop_background_command":
                report = self.engine.stop_background_command(arguments)
            elif tool_name == "launch_application":
                report = self.engine.launch_application(arguments)
            elif tool_name == "list_running_processes":
                report = self.engine.list_running_processes(arguments)
            elif tool_name == "stop_process_by_pid":
                report = self.engine.stop_process_by_pid(arguments)
            elif tool_name == "read_audit_log":
                limit_raw = arguments.get("limit", 50)
                if not isinstance(limit_raw, int) or isinstance(limit_raw, bool) or limit_raw < 1 or limit_raw > 500:
                    raise ValueError("remote-exec: limit must be an integer between 1 and 500")
                tool_filter = str(arguments.get("tool_filter", "")).strip() or None
                instance_filter = str(arguments.get("instance_filter", "")).strip() or None
                entries = self.audit_log.read_recent(
                    limit_raw,
                    tool_filter=tool_filter,
                    instance_filter=instance_filter,
                )
                report = {
                    "ok": True,
                    "audit_log": str(self.audit_log.audit_path),
                    "count": len(entries),
                    "entries": entries,
                }
            elif tool_name == "list_instances":
                scope = str(arguments.get("scope", "all")).strip().lower()
                if scope not in ("all", "project"):
                    raise ValueError("remote-exec: scope must be 'all' or 'project'")
                instances = self.registry.list_active(scope=scope) if self.registry is not None else []
                report = {
                    "ok": True,
                    "scope": scope,
                    "current_instance_id": self.engine.instance_id,
                    "count": len(instances),
                    "instances": instances,
                }
            else:
                raise ValueError(f"remote-exec: unknown tool '{tool_name}'")
        except Exception as problem:
            duration_ms = (time.monotonic() - started) * 1000.0
            error_text = str(problem)
            self.audit_log.record_event(
                event_kind="tool_call",
                transport=transport,
                client_address=client_address,
                tool_name=tool_name,
                summary=summary,
                ok=False,
                duration_ms=duration_ms,
                error_message=error_text,
            )
            return {"ok": False, "error": error_text}

        duration_ms = (time.monotonic() - started) * 1000.0
        if tool_name != "read_audit_log":
            self.audit_log.record_event(
                event_kind="tool_call",
                transport=transport,
                client_address=client_address,
                tool_name=tool_name,
                summary=summary,
                ok=bool(report.get("ok", True)),
                exit_code=report.get("exit_code") if isinstance(report.get("exit_code"), int) else None,
                process_pid=report.get("process_pid") if isinstance(report.get("process_pid"), int) else None,
                duration_ms=duration_ms,
                error_message=report.get("error") if isinstance(report.get("error"), str) else None,
            )
        return report

    def handle_jsonrpc_message(
        self,
        message: Any,
        transport: str,
        client_address: str,
    ) -> tuple[dict[str, Any] | None, bool]:
        if not isinstance(message, dict):
            return (
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected object"}},
                False,
            )
        if "id" not in message:
            return None, False

        request_id = message["id"]
        method = message.get("method")
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return (
                {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid params: expected object"}},
                False,
            )

        try:
            if method == "initialize":
                requested_version = params.get("protocolVersion")
                protocol_version = requested_version if isinstance(requested_version, str) and requested_version else "2025-03-26"
                result = {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                }
                return {"jsonrpc": "2.0", "id": request_id, "result": result}, True

            if method == "ping":
                return {"jsonrpc": "2.0", "id": request_id, "result": {}}, False

            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOL_DEFINITIONS}}, False

            if method == "resources/list":
                return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": []}}, False

            if method == "resources/templates/list":
                return {"jsonrpc": "2.0", "id": request_id, "result": {"resourceTemplates": []}}, False

            if method == "prompts/list":
                return {"jsonrpc": "2.0", "id": request_id, "result": {"prompts": []}}, False

            if method == "logging/setLevel":
                return {"jsonrpc": "2.0", "id": request_id, "result": {}}, False

            if method == "tools/call":
                tool_name = params.get("name")
                if not isinstance(tool_name, str) or not tool_name:
                    return (
                        {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Missing tool name"}},
                        False,
                    )
                arguments = params.get("arguments", {})
                if arguments is None:
                    arguments = {}
                if not isinstance(arguments, dict):
                    return (
                        {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Tool arguments must be an object"}},
                        False,
                    )
                report = self.invoke_tool(
                    tool_name,
                    arguments,
                    transport=transport,
                    client_address=client_address,
                )
                return (
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(report, ensure_ascii=False)}],
                            "isError": not bool(report.get("ok", False)),
                        },
                    },
                    False,
                )

            return (
                {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
                False,
            )
        except Exception as problem:
            return (
                {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": str(problem)}},
                False,
            )


LAN_HOSTNAME_LOOKUP_TIMEOUT_SECONDS = 1.5


def _hostname_ipv4_addresses(collected_addresses: list[str]) -> None:
    try:
        for entry in socket.getaddrinfo(socket.gethostname(), None, family=socket.AF_INET):
            collected_addresses.append(entry[4][0])
    except OSError:
        pass


def discover_lan_ipv4_addresses() -> list[str]:
    found: set[str] = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 80))
            primary = probe.getsockname()[0]
            if primary and not primary.startswith("127."):
                found.add(primary)
    except OSError:
        pass
    hostname_addresses: list[str] = []
    hostname_lookup = threading.Thread(target=_hostname_ipv4_addresses, args=(hostname_addresses,), daemon=True)
    hostname_lookup.start()
    hostname_lookup.join(LAN_HOSTNAME_LOOKUP_TIMEOUT_SECONDS)
    for address in list(hostname_addresses):
        if address and not address.startswith("127."):
            found.add(address)
    return sorted(found)


def locate_cloudflared() -> str | None:
    on_path = shutil.which("cloudflared")
    if on_path:
        return on_path
    if sys.platform == "win32":
        for candidate in (
            r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
            r"C:\Program Files\cloudflared\cloudflared.exe",
        ):
            if Path(candidate).is_file():
                return candidate
    return None


def _set_console_title(title: str) -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.kernel32.SetConsoleTitleW(title)
        except Exception:
            pass


def start_cloudflared_tunnel(
    local_port: int,
    audit_log: ProjectAuditLog,
    registry: InstanceRegistry | None = None,
) -> subprocess.Popen[bytes]:
    cloudflared_exe = locate_cloudflared()
    if not cloudflared_exe:
        raise RuntimeError(
            "remote-exec: cloudflared was not found on PATH or in Program Files"
        )
    argv = [
        cloudflared_exe,
        "tunnel",
        "--no-autoupdate",
        "--url",
        f"http://127.0.0.1:{local_port}",
    ]
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = CREATE_NO_WINDOW
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(argv, **popen_kwargs)

    def watch_tunnel_output() -> None:
        announced = False
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            text = raw_line.decode("utf-8", errors="replace").rstrip()
            if not announced:
                match = TRYCLOUDFLARE_PATTERN.search(text)
                if match:
                    announced = True
                    tunnel_url = match.group(0) + "/mcp"
                    audit_log.write_server_line(f"Cloudflared tunnel active: {tunnel_url}")
                    if registry is not None:
                        registry.update(tunnel_url=tunnel_url)
                    print("", file=sys.stderr, flush=True)
                    print("============================================================", file=sys.stderr, flush=True)
                    print(f"  HTTPS Tunnel MCP URL : {tunnel_url}", file=sys.stderr, flush=True)
                    print("  Header               : Authorization: Bearer <your-token>", file=sys.stderr, flush=True)
                    print("============================================================", file=sys.stderr, flush=True)
                    print("", file=sys.stderr, flush=True)

    threading.Thread(target=watch_tunnel_output, daemon=True).start()
    return proc


def serve_stdio(
    dispatcher: McpDispatcher,
    audit_log: ProjectAuditLog,
    registry: InstanceRegistry,
    *,
    instance_id: str,
    instance_name: str,
    max_workers: int,
) -> None:
    audit_log.write_server_line(f"Starting remote-exec-mcp {SERVER_VERSION} in concurrent stdio mode (workers={max_workers})")
    registry.register(
        {
            "instance_id": instance_id,
            "instance_name": instance_name,
            "pid": os.getpid(),
            "project_root": str(dispatcher.engine.project_root),
            "logs_directory": str(audit_log.runtime_dir),
            "transport": "stdio",
            "host": None,
            "port": None,
            "url": None,
            "lan_urls": [],
            "tunnel_url": None,
            "auth_required": False,
            "token_scope": None,
            "started_at_utc": utc_now_iso(),
            "server_version": SERVER_VERSION,
        }
    )

    stdout_lock = threading.Lock()
    in_flight_lock = threading.Lock()
    in_flight: set[Future[None]] = set()

    def write_json_line(payload: Any) -> None:
        encoded = json.dumps(payload, ensure_ascii=False)
        with stdout_lock:
            sys.stdout.write(encoded + "\n")
            sys.stdout.flush()

    def handle_parsed(parsed: Any, pool: ThreadPoolExecutor) -> None:
        if isinstance(parsed, list):
            if not parsed:
                write_json_line({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Empty JSON-RPC batch"}})
                return
            sub_futures = [
                pool.submit(dispatcher.handle_jsonrpc_message, entry, "stdio", "local-stdio")
                for entry in parsed
            ]
            replies: list[dict[str, Any]] = []
            for fut in sub_futures:
                reply, _ = fut.result()
                if reply is not None:
                    replies.append(reply)
            if replies:
                write_json_line(replies)
            return

        reply, _ = dispatcher.handle_jsonrpc_message(parsed, "stdio", "local-stdio")
        if reply is not None:
            write_json_line(reply)

    worker_count = max(2, min(int(max_workers), 256))
    try:
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="remote-exec-stdio") as pool:
            for raw_line in sys.stdin:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    write_json_line({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}})
                    continue

                fut = pool.submit(handle_parsed, parsed, pool)
                with in_flight_lock:
                    in_flight.add(fut)

                def _cleanup(done_fut: Future[None]) -> None:
                    with in_flight_lock:
                        in_flight.discard(done_fut)

                fut.add_done_callback(_cleanup)

            while True:
                with in_flight_lock:
                    pending = list(in_flight)
                if not pending:
                    break
                for fut in pending:
                    try:
                        fut.result()
                    except Exception:
                        pass
    finally:
        registry.unregister()
        dispatcher.engine.shutdown()
        audit_log.write_server_line("remote-exec-mcp stdio stopped")


def serve_http(
    dispatcher: McpDispatcher,
    token_store: BearerTokenStore,
    audit_log: ProjectAuditLog,
    registry: InstanceRegistry,
    *,
    instance_id: str,
    instance_name: str,
    host: str,
    port: int,
    auto_port: bool,
    require_auth: bool,
    allowed_origins: set[str],
    enable_tunnel: bool,
    max_workers: int,
    max_request_bytes: int,
) -> None:
    if enable_tunnel and not require_auth:
        raise ValueError("remote-exec: --tunnel requires Bearer authentication (cannot combine with --no-auth)")
    if enable_tunnel and not is_loopback_host(host):
        raise ValueError("remote-exec: --tunnel should bind locally to 127.0.0.1")

    token_source = "disabled (--no-auth)"
    created_new = False
    if require_auth:
        _, created_new, token_source = token_store.load_or_create()

    config = HttpServerConfig(
        host=host,
        port=port,
        require_auth=require_auth,
        allowed_origins=allowed_origins,
        server_name=SERVER_NAME,
        server_version=SERVER_VERSION,
        instance_id=instance_id,
        max_workers=max_workers,
        max_request_bytes=max_request_bytes,
    )
    http_server, bound_port, fallback_from = bind_http_server(
        config,
        token_store=token_store,
        audit_log=audit_log,
        dispatch_message=dispatcher.handle_jsonrpc_message,
        auto_port=auto_port,
    )
    tunnel_proc: subprocess.Popen[bytes] | None = None

    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    local_url = f"http://{display_host}:{bound_port}/mcp"
    lan_urls = [f"http://{lan_ip}:{bound_port}/mcp" for lan_ip in discover_lan_ipv4_addresses()] if host == "0.0.0.0" else []

    _set_console_title(f"remote-exec-mcp | {dispatcher.engine.project_root.name} :{bound_port} [{instance_name}]")

    registry.register(
        {
            "instance_id": instance_id,
            "instance_name": instance_name,
            "pid": os.getpid(),
            "project_root": str(dispatcher.engine.project_root),
            "logs_directory": str(audit_log.runtime_dir),
            "transport": "streamable-http",
            "host": host,
            "port": bound_port,
            "url": local_url,
            "lan_urls": lan_urls,
            "tunnel_url": None,
            "auth_required": require_auth,
            "token_scope": token_store.token_scope,
            "started_at_utc": utc_now_iso(),
            "server_version": SERVER_VERSION,
        }
    )

    audit_log.write_server_line(
        f"Listening on http://{host}:{bound_port}/mcp (auth={'on' if require_auth else 'off'}, "
        f"workers={max_workers}, project_root={dispatcher.engine.project_root}, logs={audit_log.runtime_dir})"
    )

    print(f"remote-exec-mcp {SERVER_VERSION} listening on http://{host}:{bound_port}/mcp", file=sys.stderr, flush=True)
    if fallback_from is not None:
        print(f"  Auto-port    : port {fallback_from} was in use; assigned free port {bound_port}", file=sys.stderr, flush=True)
    print(f"  Instance     : {instance_id} (name={instance_name}, pid={os.getpid()})", file=sys.stderr, flush=True)
    print(f"  Health check : http://{display_host}:{bound_port}/health", file=sys.stderr, flush=True)
    for lan_url in lan_urls:
        print(f"  LAN endpoint : {lan_url}", file=sys.stderr, flush=True)
    print(f"  Project root : {dispatcher.engine.project_root}", file=sys.stderr, flush=True)
    print(f"  Logs folder  : {audit_log.runtime_dir}", file=sys.stderr, flush=True)
    print(f"  Audit log    : {audit_log.audit_path}", file=sys.stderr, flush=True)
    print(
        f"  Concurrency  : max_workers={max_workers}, max_concurrent_commands={dispatcher.engine.max_concurrent_commands}",
        file=sys.stderr,
        flush=True,
    )
    print(
        f"  Bearer token : {token_source} (scope={token_store.token_scope}){' [newly generated]' if created_new else ''}",
        file=sys.stderr,
        flush=True,
    )
    if require_auth:
        print("  View token   : run windows\\show-token.bat (or pass --show-token)", file=sys.stderr, flush=True)
    print("  Press Ctrl+C to stop.", file=sys.stderr, flush=True)

    stop_requested = threading.Event()

    def request_shutdown(signum: int, _frame: Any) -> None:
        if not stop_requested.is_set():
            stop_requested.set()
            threading.Thread(target=http_server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig_value = getattr(signal, sig_name, None)
        if sig_value is not None:
            try:
                signal.signal(sig_value, request_shutdown)
            except ValueError:
                pass

    try:
        if enable_tunnel:
            print("  Starting cloudflared HTTPS quick tunnel...", file=sys.stderr, flush=True)
            tunnel_proc = start_cloudflared_tunnel(bound_port, audit_log, registry)
        http_server.serve_forever(poll_interval=0.25)
    finally:
        registry.unregister()
        http_server.server_close()
        if tunnel_proc is not None and tunnel_proc.poll() is None:
            terminate_process_tree(tunnel_proc.pid, force=True, kill_tree=True)
            try:
                tunnel_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        dispatcher.engine.shutdown()
        audit_log.write_server_line("remote-exec-mcp stopped")


def _copy_to_clipboard(secret_text: str) -> bool:
    if sys.platform == "win32":
        clip_exe = shutil.which("clip")
        if not clip_exe:
            return False
        result = subprocess.run(
            [clip_exe],
            input=secret_text.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
        return result.returncode == 0
    if sys.platform == "darwin":
        pbcopy = shutil.which("pbcopy")
        if not pbcopy:
            return False
        result = subprocess.run([pbcopy], input=secret_text.encode("utf-8"), check=False)
        return result.returncode == 0
    for cmd in (("wl-copy",), ("xclip", "-selection", "clipboard"), ("xsel", "--clipboard", "--input")):
        exe = shutil.which(cmd[0])
        if exe:
            result = subprocess.run([exe, *cmd[1:]], input=secret_text.encode("utf-8"), check=False)
            return result.returncode == 0
    return False


def _parse_port_arg(raw: str) -> int:
    text = raw.strip().lower()
    if text == "auto":
        return 0
    try:
        value = int(text)
    except ValueError as problem:
        raise argparse.ArgumentTypeError(f"invalid port '{raw}': pass an integer 0-65535 or 'auto'") from problem
    if value < 0 or value > 65535:
        raise argparse.ArgumentTypeError(f"port {value} out of range (0-65535)")
    return value


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=SERVER_NAME,
        description="Portable, concurrent, multi-instance Remote Execution MCP server.",
    )
    parser.add_argument("--mode", choices=("http", "stdio"), default="http", help="Transport mode (default: http).")
    parser.add_argument("--stdio", action="store_true", help="Shorthand for --mode stdio.")
    parser.add_argument("--host", default=None, help=f"HTTP bind host (default: {DEFAULT_HTTP_HOST}).")
    parser.add_argument(
        "--port",
        type=_parse_port_arg,
        default=None,
        help=f"HTTP bind port (integer, 0, or 'auto'; default: {DEFAULT_HTTP_PORT}).",
    )
    parser.add_argument(
        "--auto-port",
        action="store_true",
        help="If --port is already used by another instance, automatically scan and bind the next free port.",
    )
    parser.add_argument(
        "--strict-port",
        action="store_true",
        help="Fail instead of scanning when --port is already in use (overrides --auto-port).",
    )
    parser.add_argument("--project-root", help="Override active project root (default: auto-detected).")
    parser.add_argument("--logs-dir", help="Override project logs directory.")
    parser.add_argument("--instance", help="Optional friendly name for this instance (or env REMOTE_EXEC_INSTANCE).")
    parser.add_argument(
        "--token-scope",
        choices=("project", "instance"),
        default=None,
        help="Share one token across instances in this project (default) or isolate per instance.",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help=f"Worker threads for parallel stdio/HTTP batches and run_commands_parallel (default: {DEFAULT_MAX_WORKERS}).",
    )
    parser.add_argument(
        "--max-concurrent-commands",
        type=int,
        default=None,
        help="Max simultaneous run_command subprocesses (defaults to --max-workers).",
    )
    parser.add_argument(
        "--max-request-bytes",
        type=int,
        default=None,
        help=f"Max HTTP JSON request body size in bytes (default: {DEFAULT_MAX_REQUEST_BODY_BYTES}).",
    )
    parser.add_argument("--registry-dir", help="Override global instance registry directory.")
    parser.add_argument("--no-registry", action="store_true", help="Disable global cross-project instance registration.")
    parser.add_argument("--no-auth", action="store_true", help="Disable Bearer auth (loopback only, never with --tunnel).")
    parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="Allow a specific browser Origin header (repeatable; '*' allows any Origin).",
    )
    parser.add_argument("--tunnel", action="store_true", help="Start a co-managed cloudflared HTTPS quick tunnel.")
    parser.add_argument("--show-token", action="store_true", help="Print Bearer token and ready-to-paste MCP client JSON, then exit.")
    parser.add_argument("--copy-token", action="store_true", help="Copy Bearer token to clipboard, then exit.")
    parser.add_argument("--rotate-token", action="store_true", help="Generate and save a fresh Bearer token, then exit.")
    parser.add_argument("--print-paths", action="store_true", help="Print resolved paths as JSON (without secrets) and exit.")
    parser.add_argument("--list-instances", action="store_true", help="List live running instances across projects as JSON and exit.")
    parser.add_argument("--call", choices=TOOL_NAMES, help="Invoke a single MCP tool directly from the CLI and print JSON.")
    parser.add_argument("--arguments", default="{}", help="JSON arguments object for --call.")
    parser.add_argument("--arguments-file", type=Path, help="Path to a JSON file containing arguments for --call.")
    return parser


def main(argv: list[str] | None = None, launcher_path: Path | None = None) -> int:
    parser = build_argument_parser()
    options = parser.parse_args(argv)

    project_root = detect_project_root(launcher_path, options.project_root)
    project_cfg = load_project_config(project_root)
    runtime_dir = resolve_project_logs_dir(project_root, options.logs_dir)
    ensure_runtime_directory(runtime_dir)

    effective_host = options.host if options.host is not None else str(project_cfg.get("host") or DEFAULT_HTTP_HOST)
    if options.port is not None:
        effective_port = options.port
    elif "port" in project_cfg and project_cfg["port"] is not None:
        effective_port = _parse_port_arg(str(project_cfg["port"]))
    else:
        effective_port = DEFAULT_HTTP_PORT

    effective_token_scope = options.token_scope or (
        project_cfg.get("token_scope") if project_cfg.get("token_scope") in ("project", "instance") else "project"
    )
    effective_max_workers = (
        options.max_workers
        if options.max_workers is not None
        else int(project_cfg.get("max_workers") or DEFAULT_MAX_WORKERS)
    )
    effective_max_concurrent = (
        options.max_concurrent_commands
        if options.max_concurrent_commands is not None
        else (
            int(project_cfg["max_concurrent_commands"])
            if isinstance(project_cfg.get("max_concurrent_commands"), int)
            else None
        )
    )
    effective_max_request_bytes = (
        options.max_request_bytes
        if options.max_request_bytes is not None
        else int(project_cfg.get("max_request_bytes") or DEFAULT_MAX_REQUEST_BODY_BYTES)
    )
    cfg_origins = project_cfg.get("allow_origins")
    effective_allowed_origins = set(options.allow_origin)
    if isinstance(cfg_origins, list):
        effective_allowed_origins.update(str(item) for item in cfg_origins if isinstance(item, str) and item.strip())

    raw_instance_name = (
        options.instance
        or os.environ.get("REMOTE_EXEC_INSTANCE", "").strip()
        or str(project_cfg.get("instance") or "").strip()
    )
    project_slug = sanitize_slug(project_root.name, fallback="project")
    if raw_instance_name:
        instance_name = sanitize_slug(raw_instance_name, fallback="instance")
        instance_id = instance_name
    else:
        instance_name = project_slug
        instance_id = f"{project_slug}-{os.getpid()}-{secrets.token_hex(2)}"

    global_registry_dir = None if options.no_registry else resolve_global_registry_dir(options.registry_dir)
    registry = InstanceRegistry(
        runtime_dir,
        global_registry_dir=global_registry_dir,
        enable_global=not options.no_registry,
    )
    token_store = BearerTokenStore(
        runtime_dir,
        token_scope=effective_token_scope,
        instance_slug=instance_name,
    )
    audit_log = ProjectAuditLog(runtime_dir, instance_id=instance_id)

    if options.list_instances:
        active = registry.list_active(scope="all")
        print(
            json.dumps(
                {
                    "ok": True,
                    "count": len(active),
                    "registry_directory": str(global_registry_dir) if global_registry_dir else None,
                    "instances": active,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if options.print_paths:
        active = registry.list_active(scope="project")
        cfg_file = project_root / PROJECT_CONFIG_FILENAME
        payload = {
            "ok": True,
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "instance_id": instance_id,
            "project_root": str(project_root),
            "project_config": str(cfg_file) if cfg_file.is_file() else None,
            "logs_directory": str(runtime_dir),
            "audit_log": str(audit_log.audit_path),
            "server_log": str(audit_log.server_log_path),
            "token_file": str(token_store.token_file),
            "token_scope": token_store.token_scope,
            "token_exists": token_store.token_file.is_file(),
            "registry_directory": str(global_registry_dir) if global_registry_dir else None,
            "active_project_instances": len(active),
            "lan_ipv4_addresses": discover_lan_ipv4_addresses(),
            "cloudflared_path": locate_cloudflared(),
        }
        print(json.dumps(payload, indent=2))
        return 0

    if options.rotate_token:
        _, saved_path = token_store.rotate()
        audit_log.write_server_line(f"Bearer token rotated ({saved_path})")
        print(f"Rotated Bearer token at: {saved_path}")
        print("Running instances automatically reload the rotated token on the next request.")
        print("Run windows\\show-token.bat (or --show-token) when you need to copy it to a client.")
        return 0

    if options.show_token or options.copy_token:
        token_value, created_new, source = token_store.load_or_create()
        if options.copy_token:
            copied = _copy_to_clipboard(token_value)
            if copied:
                print(f"Copied Bearer token to clipboard (source: {source}).")
            else:
                print("remote-exec: clipboard helper unavailable; could not copy token", file=sys.stderr)
                if not options.show_token:
                    return 1
        if options.show_token:
            active_http = [
                inst for inst in registry.list_active(scope="project") if inst.get("transport") == "streamable-http"
            ]
            default_port = effective_port if effective_port > 0 else DEFAULT_HTTP_PORT
            active_url = (
                active_http[-1].get("tunnel_url") or active_http[-1].get("url")
                if active_http
                else f"http://127.0.0.1:{default_port}/mcp"
            )
            lan_ips = discover_lan_ipv4_addresses()
            sample_port = active_http[-1].get("port") if active_http else default_port
            sample_lan = f"http://{lan_ips[0]}:{sample_port}/mcp" if lan_ips else f"http://<this-pc-ip>:{sample_port}/mcp"
            print(f"Project root : {project_root}")
            print(f"Token source : {source} (scope={token_store.token_scope}){' [created now]' if created_new else ''}")
            print(f"Bearer token : {token_value}")
            if active_http:
                print(f"Live servers : {len(active_http)} active for this project:")
                for inst in active_http:
                    extra = f" | tunnel={inst['tunnel_url']}" if inst.get("tunnel_url") else ""
                    print(f"  - {inst['instance_id']} (pid={inst['pid']}): {inst['url']}{extra}")
            print("")
            print("Example MCP client config (Streamable HTTP):")
            snippet = {
                "mcpServers": {
                    "remote-exec": {
                        "type": "http",
                        "url": active_url,
                        "headers": {"Authorization": f"Bearer {token_value}"},
                    }
                }
            }
            print(json.dumps(snippet, indent=2))
            print("")
            print(f"For another machine on your LAN (after running start-lan), change url to: {sample_lan}")
            print("For remote/cloud access (after running start-tunnel), change url to the printed https://*.trycloudflare.com/mcp URL.")
        return 0

    engine = ExecutionEngine(
        project_root,
        runtime_dir,
        instance_id=instance_id,
        max_workers=effective_max_workers,
        max_concurrent_commands=effective_max_concurrent,
    )
    dispatcher = McpDispatcher(engine, audit_log, registry=registry)

    if options.call:
        try:
            raw_args = (
                options.arguments_file.read_text(encoding="utf-8")
                if options.arguments_file is not None
                else options.arguments
            )
            arguments = json.loads(raw_args)
            if not isinstance(arguments, dict):
                print(json.dumps({"ok": False, "error": "remote-exec: --arguments must decode to a JSON object"}))
                return 1
            report = dispatcher.invoke_tool(
                options.call,
                arguments,
                transport="cli",
                client_address="local-cli",
            )
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0 if report.get("ok", False) else 1
        finally:
            engine.shutdown()

    mode = "stdio" if options.stdio else options.mode
    if mode == "stdio":
        serve_stdio(
            dispatcher,
            audit_log,
            registry,
            instance_id=instance_id,
            instance_name=instance_name,
            max_workers=effective_max_workers,
        )
        return 0

    cfg_auto_port = bool(project_cfg.get("auto_port", False))
    use_auto_port = bool((options.auto_port or cfg_auto_port) and not options.strict_port)
    try:
        serve_http(
            dispatcher,
            token_store,
            audit_log,
            registry,
            instance_id=instance_id,
            instance_name=instance_name,
            host=effective_host,
            port=effective_port,
            auto_port=use_auto_port,
            require_auth=not options.no_auth,
            allowed_origins=effective_allowed_origins,
            enable_tunnel=options.tunnel,
            max_workers=effective_max_workers,
            max_request_bytes=effective_max_request_bytes,
        )
    except (ValueError, OSError) as problem:
        print(str(problem), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
