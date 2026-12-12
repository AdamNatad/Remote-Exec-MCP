from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TOOL_DIRECTORY = Path(__file__).resolve().parent
if str(TOOL_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(TOOL_DIRECTORY))

from remote_exec_mcp.exec_engine import ExecutionEngine
from remote_exec_mcp.http_transport import HttpServerConfig, RemoteExecHttpServer, bind_http_server
from remote_exec_mcp import server as mcp_server
from remote_exec_mcp.storage import (
    BearerTokenStore,
    InstanceRegistry,
    PROJECT_CONFIG_FILENAME,
    ProjectAuditLog,
    TOKEN_PREFIX,
    detect_project_root,
    ensure_runtime_directory,
    load_project_config,
    resolve_project_logs_dir,
)


class TestPortableStorageAndMultiInstance(unittest.TestCase):
    def test_portable_project_root_config_and_logs_resolution(self) -> None:
        saved_env = {
            key: os.environ.pop(key, None)
            for key in ("REMOTE_EXEC_PROJECT_ROOT", "REMOTE_EXEC_LOGS_DIR")
        }
        try:
            with tempfile.TemporaryDirectory() as raw_dir:
                base = Path(raw_dir).resolve()

                layout1 = base / "AlphaProj" / "tools" / "build" / "remote-exec-mcp" / "server.py"
                layout1.parent.mkdir(parents=True)
                layout1.write_text("", encoding="utf-8")
                self.assertEqual(detect_project_root(layout1), (base / "AlphaProj").resolve())

                layout2 = base / "BetaProj" / "tools" / "remote-exec-mcp" / "server.py"
                layout2.parent.mkdir(parents=True)
                layout2.write_text("", encoding="utf-8")
                self.assertEqual(detect_project_root(layout2), (base / "BetaProj").resolve())

                layout3_proj = base / "WebApp"
                (layout3_proj / "remote-exec-mcp").mkdir(parents=True)
                (layout3_proj / "package.json").write_text("{}", encoding="utf-8")
                layout3_script = layout3_proj / "remote-exec-mcp" / "server.py"
                layout3_script.write_text("", encoding="utf-8")
                self.assertEqual(detect_project_root(layout3_script), layout3_proj.resolve())

                mixed_case_clone_script = base / "GammaProj" / "tools" / "Remote-Exec-MCP" / "server.py"
                mixed_case_clone_script.parent.mkdir(parents=True)
                mixed_case_clone_script.write_text("", encoding="utf-8")
                self.assertEqual(detect_project_root(mixed_case_clone_script), (base / "GammaProj").resolve())

                mixed_case_project = base / "DeltaApp"
                (mixed_case_project / "Remote-Exec-MCP").mkdir(parents=True)
                (mixed_case_project / "package.json").write_text("{}", encoding="utf-8")
                mixed_case_project_script = mixed_case_project / "Remote-Exec-MCP" / "server.py"
                mixed_case_project_script.write_text("", encoding="utf-8")
                self.assertEqual(detect_project_root(mixed_case_project_script), mixed_case_project.resolve())

                self.assertEqual(detect_project_root(layout1, str(layout3_proj)), layout3_proj.resolve())

                resolved_generic = resolve_project_logs_dir(layout3_proj)
                self.assertEqual(resolved_generic, (layout3_proj / "logs" / "remote-exec-mcp").resolve())
                ensure_runtime_directory(resolved_generic)
                self.assertIn("*", (resolved_generic / ".gitignore").read_text(encoding="utf-8"))

                generic_rust = base / "GenericRust"
                (generic_rust / ".cargo").mkdir(parents=True)
                rust_target = base / "SharedRustTarget"
                (generic_rust / ".cargo" / "config.toml").write_text(
                    f'[build]\ntarget-dir = "{rust_target.as_posix()}"\n',
                    encoding="utf-8",
                )
                self.assertEqual(
                    resolve_project_logs_dir(generic_rust),
                    (rust_target / "logs" / "remote-exec-mcp").resolve(),
                )

                cfg_proj = base / "ConfiguredApp"
                cfg_proj.mkdir()
                (cfg_proj / PROJECT_CONFIG_FILENAME).write_text(
                    json.dumps({"logs_dir": "custom-runtime", "instance": "cfg-worker", "port": 9123}),
                    encoding="utf-8",
                )
                loaded_cfg = load_project_config(cfg_proj)
                self.assertEqual(loaded_cfg["instance"], "cfg-worker")
                self.assertEqual(
                    resolve_project_logs_dir(cfg_proj),
                    (cfg_proj / "custom-runtime" / "remote-exec-mcp").resolve(),
                )

                explicit_logs = base / "explicit-logs"
                self.assertEqual(
                    resolve_project_logs_dir(cfg_proj, str(explicit_logs)),
                    (explicit_logs / "remote-exec-mcp").resolve(),
                )

                os.environ["REMOTE_EXEC_LOGS_DIR"] = str(base / "env-logs")
                self.assertEqual(
                    resolve_project_logs_dir(cfg_proj),
                    (base / "env-logs" / "remote-exec-mcp").resolve(),
                )
        finally:
            for key, old_val in saved_env.items():
                if old_val is not None:
                    os.environ[key] = old_val
                else:
                    os.environ.pop(key, None)

    def test_token_store_concurrent_creation_live_rotation_and_instance_scope(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            runtime_dir = Path(raw_dir) / "remote-exec-mcp"

            def load_one() -> str:
                store = BearerTokenStore(runtime_dir, env_override="")
                token_value, _, _ = store.load_or_create()
                return token_value

            with ThreadPoolExecutor(max_workers=8) as pool:
                tokens = list(pool.map(lambda _: load_one(), range(8)))
            self.assertEqual(len(set(tokens)), 1)
            first_token = tokens[0]
            self.assertTrue(first_token.startswith(TOKEN_PREFIX))

            live_store = BearerTokenStore(runtime_dir, env_override="")
            loaded, created_again, _ = live_store.load_or_create()
            self.assertFalse(created_again)
            self.assertEqual(loaded, first_token)
            self.assertTrue(live_store.verify(first_token))

            if sys.platform == "win32":
                self.assertNotIn(first_token.encode("utf-8"), live_store.token_file.read_bytes())

            time.sleep(0.02)
            rotator = BearerTokenStore(runtime_dir, env_override="")
            rotated_token, _ = rotator.rotate()
            self.assertNotEqual(rotated_token, first_token)
            self.assertFalse(live_store.verify(first_token))
            self.assertTrue(live_store.verify(rotated_token))

            inst_a = BearerTokenStore(runtime_dir, env_override="", token_scope="instance", instance_slug="worker-a")
            inst_b = BearerTokenStore(runtime_dir, env_override="", token_scope="instance", instance_slug="worker-b")
            tok_a, _, _ = inst_a.load_or_create()
            tok_b, _, _ = inst_b.load_or_create()
            self.assertNotEqual(tok_a, tok_b)
            self.assertNotEqual(tok_a, rotated_token)
            self.assertTrue(inst_a.verify(tok_a))
            self.assertFalse(inst_a.verify(tok_b))

    def test_audit_log_redacts_env_and_stdin_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            runtime_dir = Path(raw_dir) / "remote-exec-mcp"
            audit_a = ProjectAuditLog(runtime_dir, instance_id="inst-a")
            engine_a = ExecutionEngine(Path(raw_dir), runtime_dir, instance_id="inst-a")
            dispatcher_a = mcp_server.McpDispatcher(engine_a, audit_a)

            try:
                env_secret = "TOP_SECRET_ENV_98765"
                stdin_secret = "TOP_SECRET_STDIN_44321"
                report = dispatcher_a.invoke_tool(
                    "run_command",
                    {
                        "executable": sys.executable,
                        "arguments": ["-c", "import os, sys; print(os.environ['TEST_SECRET_KEY']); print(sys.stdin.read().strip())"],
                        "environment": {"TEST_SECRET_KEY": env_secret},
                        "stdin_text": stdin_secret + "\n",
                    },
                    transport="test",
                    client_address="unit-test",
                )
                self.assertTrue(report["ok"], report)
                self.assertIn(env_secret, report["stdout"])
                self.assertIn(stdin_secret, report["stdout"])

                raw_audit = audit_a.audit_path.read_text(encoding="utf-8")
                self.assertNotIn(env_secret, raw_audit)
                self.assertNotIn(stdin_secret, raw_audit)
                self.assertIn("TEST_SECRET_KEY", raw_audit)

                audit_b = ProjectAuditLog(runtime_dir, instance_id="inst-b")
                audit_b.record_event(
                    event_kind="tool_call",
                    transport="test",
                    client_address="unit-test",
                    tool_name="remote_host_status",
                    ok=True,
                )

                only_a = audit_a.read_recent(10, instance_filter="inst-a")
                self.assertEqual(len(only_a), 1)
                self.assertEqual(only_a[0]["instance_id"], "inst-a")
                self.assertEqual(only_a[0]["summary"]["environment_keys"], ["TEST_SECRET_KEY"])
                self.assertGreater(only_a[0]["summary"]["stdin_bytes"], 0)

                only_status = audit_a.read_recent(10, tool_filter="remote_host_status")
                self.assertEqual(len(only_status), 1)
                self.assertEqual(only_status[0]["instance_id"], "inst-b")
            finally:
                engine_a.shutdown()


class TestExecutionEngineAndParallelism(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = self.root / "logs" / "remote-exec-mcp"
        ensure_runtime_directory(self.runtime)
        self.engine = ExecutionEngine(self.root, self.runtime, instance_id="test-engine", max_workers=16)

    def tearDown(self) -> None:
        self.engine.shutdown()
        self._tmp.cleanup()

    def test_host_status_and_flexible_aliases(self) -> None:
        status = self.engine.host_status()
        self.assertTrue(status["ok"])
        self.assertEqual(status["instance_id"], "test-engine")
        self.assertEqual(status["max_workers"], 16)
        self.assertEqual(Path(status["project_root"]), self.root.resolve())
        self.assertTrue(status["available_shells"])

        sub = self.root / "subdir"
        sub.mkdir()
        os.environ["REMOTE_EXEC_TOKEN"] = "do-not-leak-to-child"
        try:
            res = self.engine.run_command(
                {
                    "executable": sys.executable,
                    "args": [
                        "-c",
                        "import os, pathlib, sys; print(pathlib.Path.cwd().name); print(os.environ['ALIAS_VAR']); print('LEAK' if 'REMOTE_EXEC_TOKEN' in os.environ else 'CLEAN')",
                    ],
                    "cwd": "subdir",
                    "env": {"ALIAS_VAR": "alias-ok"},
                    "timeout": 15,
                }
            )
        finally:
            os.environ.pop("REMOTE_EXEC_TOKEN", None)
        self.assertTrue(res["ok"], res)
        self.assertIn("subdir", res["stdout"])
        self.assertIn("alias-ok", res["stdout"])
        self.assertIn("CLEAN", res["stdout"])
        self.assertNotIn("LEAK", res["stdout"])

        if sys.platform == "win32":
            pwsh_res = self.engine.run_command({"command": "Write-Output 'ok-café-✓'", "shell": "pwsh"})
            self.assertTrue(pwsh_res["ok"], pwsh_res)
            self.assertIn("ok-café-✓", pwsh_res["stdout"])

            cmd_fail = self.engine.run_command({"command": "echo bad & exit /b 7", "shell": "cmd"})
            self.assertFalse(cmd_fail["ok"])
            self.assertEqual(cmd_fail["exit_code"], 7)

    def test_run_command_stdin_truncation_and_timeout(self) -> None:
        piped = self.engine.run_command(
            {
                "executable": sys.executable,
                "arguments": ["-c", "import sys; print(sys.stdin.read().upper())"],
                "stdin_text": "hello-stdin",
            }
        )
        self.assertTrue(piped["ok"], piped)
        self.assertEqual(piped["stdout"].strip(), "HELLO-STDIN")

        truncated = self.engine.run_command(
            {
                "executable": sys.executable,
                "arguments": ["-c", "print('A' * 12000)"],
                "max_output_bytes": 512,
            }
        )
        self.assertTrue(truncated["ok"])
        self.assertTrue(truncated["stdout_truncated"])
        self.assertLessEqual(len(truncated["stdout"].encode("utf-8")), 512)
        self.assertGreaterEqual(truncated["stdout_total_bytes"], 12000)

        timed = self.engine.run_command(
            {
                "executable": sys.executable,
                "arguments": ["-c", "import time; time.sleep(10)"],
                "timeout_seconds": 0.5,
            }
        )
        self.assertFalse(timed["ok"])
        self.assertTrue(timed["timed_out"])

    def test_run_commands_parallel_is_truly_concurrent_and_supports_fail_fast(self) -> None:
        batch_specs = [
            {
                "label": f"sleep-{idx}",
                "executable": sys.executable,
                "arguments": ["-c", f"import time; time.sleep(0.45); print('done-{idx}')"],
            }
            for idx in range(6)
        ]
        started = time.monotonic()
        report = self.engine.run_commands_parallel({"commands": batch_specs, "max_parallel": 6})
        elapsed = time.monotonic() - started

        self.assertTrue(report["ok"], report)
        self.assertEqual(report["succeeded_count"], 6)
        self.assertEqual(report["failed_count"], 0)
        self.assertLess(elapsed, 2.2, f"Expected parallel execution < 2.2s, took {elapsed:.2f}s")
        for idx, item in enumerate(report["results"]):
            self.assertEqual(item["index"], idx)
            self.assertEqual(item["label"], f"sleep-{idx}")
            self.assertEqual(item["stdout"].strip(), f"done-{idx}")

        ff_report = self.engine.run_commands_parallel(
            {
                "max_parallel": 1,
                "fail_fast": True,
                "commands": [
                    {"label": "fail-first", "executable": sys.executable, "arguments": ["-c", "import sys; sys.exit(3)"]},
                    {"label": "should-skip", "executable": sys.executable, "arguments": ["-c", "print('never')"]},
                ],
            }
        )
        self.assertFalse(ff_report["ok"])
        self.assertEqual(ff_report["failed_count"], 1)
        self.assertEqual(ff_report["skipped_count"], 1)
        self.assertTrue(ff_report["results"][1].get("skipped"))

    def test_background_command_lifecycle_and_wait_seconds(self) -> None:
        quick = self.engine.start_background_command(
            {
                "executable": sys.executable,
                "arguments": ["-u", "-c", "import sys, time; data=sys.stdin.read().strip(); time.sleep(0.25); print('got:' + data, flush=True)"],
                "stdin_text": "payload-42\n",
                "label": "quick-bg",
            }
        )
        self.assertTrue(quick["ok"])
        waited = self.engine.get_background_command({"job_key": quick["job_key"], "wait_seconds": 5.0})
        self.assertEqual(waited["status"], "exited")
        self.assertEqual(waited["exit_code"], 0)
        self.assertIn("got:payload-42", waited["stdout_tail"])
        self.assertTrue((Path(quick["stdout_log"]).parent / "meta.json").is_file())

        sleeper = self.engine.start_background_command(
            {
                "executable": sys.executable,
                "arguments": ["-u", "-c", "import time; print('bg-ready', flush=True); time.sleep(30)"],
                "label": "unit-test-sleeper",
            }
        )
        job_key = sleeper["job_key"]
        deadline = time.monotonic() + 5.0
        polled: dict = {}
        while time.monotonic() < deadline:
            polled = self.engine.get_background_command({"job_key": job_key})
            if "bg-ready" in polled.get("stdout_tail", ""):
                break
            time.sleep(0.1)
        self.assertIn("bg-ready", polled.get("stdout_tail", ""))
        self.assertEqual(polled["status"], "running")

        running_list = self.engine.list_background_commands({"include_finished": False})
        self.assertEqual(running_list["count"], 1)

        stopped = self.engine.stop_background_command({"job_key": job_key, "force": True, "kill_tree": True})
        self.assertTrue(stopped["ok"], stopped)
        self.assertEqual(stopped["status"], "exited")

    def test_launch_application_list_and_stop_process(self) -> None:
        launched = self.engine.launch_application(
            {
                "target": sys.executable,
                "arguments": ["-c", "import time; time.sleep(25)"],
                "window_style": "hidden",
                "launch_mode": "process",
            }
        )
        self.assertTrue(launched["ok"], launched)
        pid = launched["process_pid"]
        self.assertIsInstance(pid, int)
        try:
            listed = self.engine.list_running_processes({"name_filter": "python", "limit": 200})
            self.assertTrue(listed["ok"])
            found_pids = {row["process_pid"] for row in listed["processes"]}
            self.assertIn(pid, found_pids)
        finally:
            stop_result = self.engine.stop_process_by_pid({"process_pid": pid, "force": True})
            self.assertTrue(stop_result["ok"], stop_result)

        if sys.platform == "win32":
            shell_launched = self.engine.launch_application(
                {
                    "target": sys.executable,
                    "arguments": ["-c", "import time; time.sleep(25)"],
                    "window_style": "hidden",
                    "launch_mode": "shell_open",
                }
            )
            self.assertTrue(shell_launched["ok"], shell_launched)
            self.assertEqual(shell_launched["effective_launch_mode"], "shell_open")
            shell_pid = shell_launched["process_pid"]
            self.assertIsInstance(shell_pid, int)
            stop_shell = self.engine.stop_process_by_pid({"process_pid": shell_pid, "force": True})
            self.assertTrue(stop_shell["ok"], stop_shell)

        with self.assertRaises(ValueError):
            self.engine.stop_process_by_pid({"process_pid": os.getpid(), "force": True})
        with self.assertRaises(ValueError):
            self.engine.stop_process_by_pid({"process_pid": 4, "force": True})


class TestHttpTransportConcurrencyAndMultiInstance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "ProjectA"
        self.root.mkdir()
        self.runtime = self.root / "logs" / "remote-exec-mcp"
        self.registry_dir = self.base / "global-registry"
        ensure_runtime_directory(self.runtime)
        self.registry = InstanceRegistry(self.runtime, global_registry_dir=self.registry_dir, enable_global=True)
        self.token_store = BearerTokenStore(self.runtime, env_override="")
        self.token, _, _ = self.token_store.load_or_create()
        self.audit_log = ProjectAuditLog(self.runtime, instance_id="inst-a")
        self.engine = ExecutionEngine(self.root, self.runtime, instance_id="inst-a", max_workers=16)
        self.dispatcher = mcp_server.McpDispatcher(self.engine, self.audit_log, registry=self.registry)
        config = HttpServerConfig(host="127.0.0.1", port=0, require_auth=True, instance_id="inst-a", max_workers=16)
        self.http_server = RemoteExecHttpServer(
            config,
            token_store=self.token_store,
            audit_log=self.audit_log,
            dispatch_message=self.dispatcher.handle_jsonrpc_message,
        )
        self.port = self.http_server.server_address[1]
        self.registry.register(
            {
                "instance_id": "inst-a",
                "instance_name": "inst-a",
                "pid": os.getpid(),
                "project_root": str(self.root),
                "logs_directory": str(self.runtime),
                "transport": "streamable-http",
                "host": "127.0.0.1",
                "port": self.port,
                "url": f"http://127.0.0.1:{self.port}/mcp",
                "started_at_utc": "2026-12-12T00:00:00.000Z",
            }
        )
        self.thread = threading.Thread(target=self.http_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.registry.unregister()
        self.http_server.shutdown()
        self.http_server.server_close()
        self.thread.join(timeout=5)
        self.engine.shutdown()
        self._tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
        port: int | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=15)
        try:
            req_headers = dict(headers or {})
            raw_body: bytes | None = None
            if body is not None:
                raw_body = json.dumps(body).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=raw_body, headers=req_headers)
            resp = conn.getresponse()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, resp.read()
        finally:
            conn.close()

    def _request_chunked(self, path: str, body: Any, headers: dict[str, str]) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            encoded = json.dumps(body).encode("utf-8")
            half = max(1, len(encoded) // 2)
            part1, part2 = encoded[:half], encoded[half:]
            chunked_payload = (
                f"{len(part1):x}\r\n".encode("ascii")
                + part1
                + b"\r\n"
                + f"{len(part2):x}\r\n".encode("ascii")
                + part2
                + b"\r\n0\r\n\r\n"
            )
            conn.putrequest("POST", path)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Transfer-Encoding", "chunked")
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.endheaders()
            conn.send(chunked_payload)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_refuses_no_auth_on_lan_bind(self) -> None:
        lan_no_auth = HttpServerConfig(host="0.0.0.0", port=0, require_auth=False)
        with self.assertRaises(ValueError):
            RemoteExecHttpServer(
                lan_no_auth,
                token_store=self.token_store,
                audit_log=self.audit_log,
                dispatch_message=self.dispatcher.handle_jsonrpc_message,
            )

    def test_http_health_auth_chunked_mcp_methods_and_lifecycle(self) -> None:
        self.assertEqual(self.http_server.server_name, "127.0.0.1")
        self.assertEqual(self.http_server.server_port, self.port)

        status, _, body = self._request("GET", "/health")
        self.assertEqual(status, 200)
        health = json.loads(body.decode("utf-8"))
        self.assertTrue(health["ok"])
        self.assertEqual(health["instance_id"], "inst-a")
        self.assertTrue(health["auth_required"])
        self.assertNotIn(self.token, body.decode("utf-8"))

        status, headers, _ = self._request("POST", "/mcp", body={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(status, 401)
        self.assertIn("bearer", headers.get("www-authenticate", "").lower())

        wrong_token = "rxmcp_attacker_probe_token"
        status, _, _ = self._request(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": f"Bearer {wrong_token}"},
        )
        self.assertEqual(status, 401)
        self.assertNotIn(wrong_token, self.audit_log.audit_path.read_text(encoding="utf-8"))

        status, _, body = self._request(
            "POST",
            "/mcp/",
            body={"jsonrpc": "2.0", "id": 10, "method": "ping"},
            headers={"X-API-Key": self.token},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["result"], {})

        status, _, _ = self._request(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": f"Bearer {self.token}", "Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)

        auth = {"Authorization": f"Bearer {self.token}"}

        status, body = self._request_chunked("/mcp", {"jsonrpc": "2.0", "id": 11, "method": "ping"}, auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["result"], {})

        status, headers, body = self._request(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            headers=auth,
        )
        self.assertEqual(status, 200)
        session_id = headers.get("mcp-session-id")
        self.assertTrue(session_id)
        session_headers = {**auth, "Mcp-Session-Id": session_id}

        for extra_method, expected_key in (
            ("resources/list", "resources"),
            ("resources/templates/list", "resourceTemplates"),
            ("prompts/list", "prompts"),
        ):
            status, _, body = self._request(
                "POST",
                "/mcp",
                body={"jsonrpc": "2.0", "id": 20, "method": extra_method},
                headers=session_headers,
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body.decode("utf-8"))["result"][expected_key], [])

        status, _, body = self._request(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=session_headers,
        )
        self.assertEqual(status, 202)
        self.assertEqual(body, b"")

        status, _, body = self._request(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=session_headers,
        )
        self.assertEqual(status, 200)
        tools = json.loads(body.decode("utf-8"))["result"]["tools"]
        self.assertEqual(len(tools), len(mcp_server.TOOL_DEFINITIONS))
        tool_names = {t["name"] for t in tools}
        self.assertIn("run_commands_parallel", tool_names)
        self.assertIn("list_instances", tool_names)

        status, headers, body = self._request(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 4, "method": "ping"},
            headers={**session_headers, "Accept": "text/event-stream"},
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("content-type", ""))

        status, headers, _ = self._request("GET", "/mcp", headers=session_headers)
        self.assertEqual(status, 405)

        status, _, _ = self._request("DELETE", "/mcp", headers=session_headers)
        self.assertEqual(status, 204)
        status, _, _ = self._request("POST", "/mcp", body={"jsonrpc": "2.0", "id": 7, "method": "ping"}, headers=session_headers)
        self.assertEqual(status, 404)

    def test_http_non_blocking_parallel_requests_and_parallel_jsonrpc_batch(self) -> None:
        auth = {"Authorization": f"Bearer {self.token}"}
        slow_done = threading.Event()
        slow_result: list[tuple[int, bytes]] = []

        def run_slow() -> None:
            status, _, body = self._request(
                "POST",
                "/mcp",
                body={
                    "jsonrpc": "2.0",
                    "id": 100,
                    "method": "tools/call",
                    "params": {
                        "name": "run_command",
                        "arguments": {"executable": sys.executable, "arguments": ["-c", "import time; time.sleep(0.9); print('slow-ok')"]},
                    },
                },
                headers=auth,
            )
            slow_result.append((status, body))
            slow_done.set()

        slow_thread = threading.Thread(target=run_slow)
        slow_thread.start()
        time.sleep(0.15)

        t0 = time.monotonic()
        h_status, _, _ = self._request("GET", "/health")
        s_status, _, s_body = self._request(
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 101, "method": "tools/call", "params": {"name": "remote_host_status", "arguments": {}}},
            headers=auth,
        )
        fast_elapsed = time.monotonic() - t0
        self.assertEqual(h_status, 200)
        self.assertEqual(s_status, 200)
        self.assertLess(fast_elapsed, 0.5, f"Status call blocked behind slow command ({fast_elapsed:.2f}s)")
        status_json = json.loads(json.loads(s_body.decode("utf-8"))["result"]["content"][0]["text"])
        self.assertGreaterEqual(status_json["active_sync_commands"], 1)
        self.assertFalse(slow_done.is_set(), "Fast call should finish before slow 0.9s command")

        batch_start = time.monotonic()
        batch_body = [
            {
                "jsonrpc": "2.0",
                "id": 200 + i,
                "method": "tools/call",
                "params": {
                    "name": "run_command",
                    "arguments": {"executable": sys.executable, "arguments": ["-c", f"import time; time.sleep(0.45); print('b-{i}')"]},
                },
            }
            for i in range(4)
        ]
        b_status, _, b_raw = self._request("POST", "/mcp", body=batch_body, headers=auth)
        batch_elapsed = time.monotonic() - batch_start
        self.assertEqual(b_status, 200)
        self.assertLess(batch_elapsed, 1.7, f"JSON-RPC batch ran sequentially ({batch_elapsed:.2f}s)")
        replies = json.loads(b_raw.decode("utf-8"))
        self.assertEqual([r["id"] for r in replies], [200, 201, 202, 203])

        slow_thread.join(timeout=5)
        self.assertTrue(slow_done.is_set())
        self.assertEqual(slow_result[0][0], 200)

    def test_multi_instance_auto_port_and_cross_project_registry(self) -> None:
        project_b = self.base / "ProjectB"
        project_b.mkdir()
        runtime_b = project_b / "logs" / "remote-exec-mcp"
        ensure_runtime_directory(runtime_b)
        registry_b = InstanceRegistry(runtime_b, global_registry_dir=self.registry_dir, enable_global=True)
        token_store_b = BearerTokenStore(runtime_b, env_override="")
        token_b, _, _ = token_store_b.load_or_create()
        audit_b = ProjectAuditLog(runtime_b, instance_id="inst-b")
        engine_b = ExecutionEngine(project_b, runtime_b, instance_id="inst-b", max_workers=8)
        dispatcher_b = mcp_server.McpDispatcher(engine_b, audit_b, registry=registry_b)

        (self.registry_dir / "dead-instance.json").write_text(
            json.dumps({"instance_id": "dead-ghost", "pid": 999999, "url": "http://127.0.0.1:9999/mcp"}),
            encoding="utf-8",
        )

        config_b = HttpServerConfig(host="127.0.0.1", port=self.port, require_auth=True, instance_id="inst-b")
        with mock.patch("socket.getfqdn", side_effect=AssertionError("unexpected socket.getfqdn lookup")):
            server_b, bound_port_b, fallback_from = bind_http_server(
                config_b,
                token_store=token_store_b,
                audit_log=audit_b,
                dispatch_message=dispatcher_b.handle_jsonrpc_message,
                auto_port=True,
            )
        self.assertEqual(server_b.server_name, "127.0.0.1")
        self.assertEqual(server_b.server_port, bound_port_b)
        thread_b = threading.Thread(target=server_b.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread_b.start()
        try:
            self.assertNotEqual(bound_port_b, self.port)
            self.assertEqual(fallback_from, self.port)

            registry_b.register(
                {
                    "instance_id": "inst-b",
                    "instance_name": "inst-b",
                    "pid": os.getpid(),
                    "project_root": str(project_b),
                    "logs_directory": str(runtime_b),
                    "transport": "streamable-http",
                    "host": "127.0.0.1",
                    "port": bound_port_b,
                    "url": f"http://127.0.0.1:{bound_port_b}/mcp",
                    "started_at_utc": "2026-12-12T00:00:01.000Z",
                }
            )

            status, _, body = self._request(
                "POST",
                "/mcp",
                body={"jsonrpc": "2.0", "id": 301, "method": "tools/call", "params": {"name": "list_instances", "arguments": {"scope": "all"}}},
                headers={"Authorization": f"Bearer {self.token}"},
            )
            self.assertEqual(status, 200)
            listed = json.loads(json.loads(body.decode("utf-8"))["result"]["content"][0]["text"])
            ids = {row["instance_id"] for row in listed["instances"]}
            self.assertEqual(ids, {"inst-a", "inst-b"})
            self.assertFalse((self.registry_dir / "dead-instance.json").exists())

            status_b, _, body_b = self._request(
                "POST",
                "/mcp",
                body={"jsonrpc": "2.0", "id": 302, "method": "tools/call", "params": {"name": "remote_host_status", "arguments": {}}},
                headers={"Authorization": f"Bearer {token_b}"},
                port=bound_port_b,
            )
            self.assertEqual(status_b, 200)
            info_b = json.loads(json.loads(body_b.decode("utf-8"))["result"]["content"][0]["text"])
            self.assertEqual(info_b["instance_id"], "inst-b")
            self.assertEqual(Path(info_b["project_root"]), project_b.resolve())
        finally:
            registry_b.unregister()
            server_b.shutdown()
            server_b.server_close()
            thread_b.join(timeout=5)
            engine_b.shutdown()


class TestConcurrentStdioAndCli(unittest.TestCase):
    def test_stdio_concurrent_non_blocking_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            requests = "\n".join(
                [
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {
                                "name": "run_command",
                                "arguments": {"executable": sys.executable, "arguments": ["-c", "import time; time.sleep(0.75); print('slow-stdio')"]},
                            },
                        }
                    ),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {
                                "name": "run_command",
                                "arguments": {"executable": sys.executable, "arguments": ["-c", "print('fast-stdio')"]},
                            },
                        }
                    ),
                ]
            ) + "\n"

            started = time.monotonic()
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(TOOL_DIRECTORY / "server.py"),
                    "--stdio",
                    "--no-registry",
                    "--project-root",
                    raw_dir,
                    "--logs-dir",
                    raw_dir,
                ],
                input=requests.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            lines = [line for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
            self.assertEqual(len(lines), 3)
            replies = [json.loads(line) for line in lines]
            reply_ids_in_order = [r["id"] for r in replies]
            self.assertLess(
                reply_ids_in_order.index(2),
                reply_ids_in_order.index(1),
                f"Expected concurrent stdio ping(2) before slow(1), got order {reply_ids_in_order}",
            )
            self.assertLess(elapsed, 3.0)

    def test_cli_print_paths_list_instances_and_parallel_call(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            paths_proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(TOOL_DIRECTORY / "server.py"),
                    "--print-paths",
                    "--no-registry",
                    "--project-root",
                    raw_dir,
                    "--logs-dir",
                    raw_dir,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
            self.assertEqual(paths_proc.returncode, 0, paths_proc.stderr.decode("utf-8", errors="replace"))
            paths_json = json.loads(paths_proc.stdout.decode("utf-8"))
            self.assertTrue(paths_json["ok"])
            self.assertEqual(paths_json["version"], mcp_server.SERVER_VERSION)

            inst_proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(TOOL_DIRECTORY / "server.py"),
                    "--list-instances",
                    "--no-registry",
                    "--project-root",
                    raw_dir,
                    "--logs-dir",
                    raw_dir,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
            self.assertEqual(inst_proc.returncode, 0, inst_proc.stderr.decode("utf-8", errors="replace"))
            self.assertTrue(json.loads(inst_proc.stdout.decode("utf-8"))["ok"])

            batch_args = json.dumps(
                {
                    "commands": [
                        {"label": "one", "executable": sys.executable, "arguments": ["-c", "print('p1')"]},
                        {"label": "two", "executable": sys.executable, "arguments": ["-c", "print('p2')"]},
                    ]
                }
            )
            call_proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(TOOL_DIRECTORY / "server.py"),
                    "--no-registry",
                    "--project-root",
                    raw_dir,
                    "--logs-dir",
                    raw_dir,
                    "--call",
                    "run_commands_parallel",
                    "--arguments",
                    batch_args,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
            self.assertEqual(call_proc.returncode, 0, call_proc.stderr.decode("utf-8", errors="replace"))
            call_json = json.loads(call_proc.stdout.decode("utf-8"))
            self.assertTrue(call_json["ok"])
            self.assertEqual(call_json["succeeded_count"], 2)

    def test_two_live_os_subprocesses_auto_port_and_copied_folder_portability(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            base = Path(raw_dir).resolve()
            copied_project = base / "IndependentApp"
            copied_tool = copied_project / "tools" / "remote-exec-mcp"
            copied_project.mkdir(parents=True)
            (copied_project / "package.json").write_text('{"name":"independent-app"}', encoding="utf-8")
            shutil.copytree(
                TOOL_DIRECTORY,
                copied_tool,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )

            check_proc = subprocess.run(
                [sys.executable, "-I", "-B", str(copied_tool / "server.py"), "--print-paths", "--no-registry"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
            self.assertEqual(check_proc.returncode, 0, check_proc.stderr.decode("utf-8", errors="replace"))
            info = json.loads(check_proc.stdout.decode("utf-8"))
            self.assertEqual(Path(info["project_root"]), copied_project)
            self.assertEqual(Path(info["logs_directory"]), copied_project / "logs" / "remote-exec-mcp")

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", 0))
                base_port = probe.getsockname()[1]

            reg_dir = base / "shared-registry"
            other_project = base / "SecondApp"
            other_project.mkdir()

            proc1 = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(copied_tool / "server.py"),
                    "--mode",
                    "http",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(base_port),
                    "--auto-port",
                    "--instance",
                    "app-one",
                    "--registry-dir",
                    str(reg_dir),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            proc2: subprocess.Popen[bytes] | None = None

            def stop_subprocess_and_capture_stderr(process: subprocess.Popen[bytes]) -> tuple[int | None, str]:
                if process.poll() is None:
                    process.terminate()
                try:
                    _, stderr_bytes = process.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    _, stderr_bytes = process.communicate(timeout=5)
                return process.returncode, (stderr_bytes or b"").decode("utf-8", errors="replace").strip()

            try:
                registry_probe = InstanceRegistry(
                    copied_project / "logs" / "remote-exec-mcp",
                    global_registry_dir=reg_dir,
                    enable_global=True,
                )
                deadline = time.monotonic() + 10.0
                active1: list[dict] = []
                while time.monotonic() < deadline:
                    active1 = registry_probe.list_active(scope="all")
                    if any(r.get("instance_id") == "app-one" for r in active1):
                        break
                    if proc1.poll() is not None:
                        break
                    time.sleep(0.1)
                if not any(r.get("instance_id") == "app-one" for r in active1):
                    returncode1, stderr1 = stop_subprocess_and_capture_stderr(proc1)
                    self.fail(
                        f"First subprocess did not register (returncode={returncode1}, stderr={stderr1!r})"
                    )
                port1 = next(r["port"] for r in active1 if r["instance_id"] == "app-one")

                proc2 = subprocess.Popen(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        str(copied_tool / "server.py"),
                        "--mode",
                        "http",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port1),
                        "--auto-port",
                        "--project-root",
                        str(other_project),
                        "--instance",
                        "app-two",
                        "--registry-dir",
                        str(reg_dir),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )

                deadline = time.monotonic() + 10.0
                active_both: list[dict] = []
                while time.monotonic() < deadline:
                    active_both = registry_probe.list_active(scope="all")
                    if {r.get("instance_id") for r in active_both} >= {"app-one", "app-two"}:
                        break
                    if proc2.poll() is not None:
                        break
                    time.sleep(0.1)

                by_id = {r["instance_id"]: r for r in active_both}
                self.assertIn("app-one", by_id)
                if "app-two" not in by_id:
                    returncode2, stderr2 = stop_subprocess_and_capture_stderr(proc2)
                    self.fail(
                        f"Second subprocess did not register (returncode={returncode2}, stderr={stderr2!r})"
                    )
                port2 = by_id["app-two"]["port"]
                self.assertNotEqual(port1, port2, "Second OS process must bind a distinct port via --auto-port")

                for expected_id, port in (("app-one", port1), ("app-two", port2)):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request("GET", "/health")
                        resp = conn.getresponse()
                        payload = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(payload["instance_id"], expected_id)
                    finally:
                        conn.close()
            finally:
                for proc in (proc2, proc1):
                    if proc is not None and proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5)
                    if proc is not None and proc.stderr is not None:
                        proc.stderr.close()


class TestPackageEntryPoints(unittest.TestCase):
    def test_installed_package_without_launcher_uses_current_directory_as_project_root(self) -> None:
        saved_project_root = os.environ.pop("REMOTE_EXEC_PROJECT_ROOT", None)
        try:
            self.assertEqual(detect_project_root(None), Path.cwd().resolve())
            with tempfile.TemporaryDirectory() as raw_dir:
                self.assertEqual(detect_project_root(None, raw_dir), Path(raw_dir).resolve())
        finally:
            if saved_project_root is not None:
                os.environ["REMOTE_EXEC_PROJECT_ROOT"] = saved_project_root

    def test_python_dash_m_package_prints_paths_and_answers_stdio_initialize(self) -> None:
        package_environment = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "REMOTE_EXEC_PROJECT_ROOT")}
        with tempfile.TemporaryDirectory() as raw_dir:
            paths_proc = subprocess.run(
                [sys.executable, "-B", "-m", "remote_exec_mcp", "--print-paths", "--no-registry", "--project-root", raw_dir, "--logs-dir", raw_dir],
                cwd=TOOL_DIRECTORY,
                env=package_environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
            self.assertEqual(paths_proc.returncode, 0, paths_proc.stderr.decode("utf-8", errors="replace"))
            paths_json = json.loads(paths_proc.stdout.decode("utf-8"))
            self.assertEqual(paths_json["version"], mcp_server.SERVER_VERSION)
            self.assertEqual(Path(paths_json["project_root"]), Path(raw_dir).resolve())

            initialize_request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}) + "\n"
            stdio_proc = subprocess.run(
                [sys.executable, "-B", "-m", "remote_exec_mcp", "--stdio", "--no-registry", "--project-root", raw_dir, "--logs-dir", raw_dir],
                cwd=TOOL_DIRECTORY,
                env=package_environment,
                input=initialize_request.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
            )
            self.assertEqual(stdio_proc.returncode, 0, stdio_proc.stderr.decode("utf-8", errors="replace"))
            initialize_reply = json.loads(stdio_proc.stdout.decode("utf-8").strip().splitlines()[0])
            self.assertEqual(initialize_reply["id"], 1)
            self.assertEqual(initialize_reply["result"]["serverInfo"], {"name": "remote-exec-mcp", "version": mcp_server.SERVER_VERSION})


if __name__ == "__main__":
    unittest.main()
