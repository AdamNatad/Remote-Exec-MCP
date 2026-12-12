from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

from .storage import redact_environment_keys, utc_now_iso


DEFAULT_TIMEOUT_SECONDS = 60.0
MAX_TIMEOUT_SECONDS = 86_400.0
DEFAULT_MAX_OUTPUT_BYTES = 65_536
MAX_OUTPUT_BYTES_LIMIT = 4 * 1024 * 1024
DEFAULT_TAIL_BYTES = 16_384
MAX_TAIL_BYTES_LIMIT = 1024 * 1024
MAX_STDIN_BYTES = 4 * 1024 * 1024
MAX_PARALLEL_BATCH_ITEMS = 64
MAX_WAIT_SECONDS = 60.0
DEFAULT_MAX_WORKERS = 32

WIN32_SW_HIDE = 0
WIN32_SW_SHOWNORMAL = 1
WIN32_SW_SHOWMINIMIZED = 2
WIN32_SW_SHOWMAXIMIZED = 3

WINDOW_STYLE_TO_WIN32 = {
    "normal": WIN32_SW_SHOWNORMAL,
    "minimized": WIN32_SW_SHOWMINIMIZED,
    "maximized": WIN32_SW_SHOWMAXIMIZED,
    "hidden": WIN32_SW_HIDE,
}

WINDOW_STYLE_TO_POWERSHELL = {
    "normal": "Normal",
    "minimized": "Minimized",
    "maximized": "Maximized",
    "hidden": "Hidden",
}

CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
STARTF_USESHOWWINDOW = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)


def discover_available_shells() -> dict[str, str]:
    found: dict[str, str] = {}
    candidates = ("pwsh", "powershell", "cmd") if sys.platform == "win32" else ("bash", "zsh", "sh", "pwsh")
    for shell_name in candidates:
        resolved = shutil.which(shell_name)
        if resolved:
            found[shell_name] = resolved

    if sys.platform == "win32":
        bash_resolved = shutil.which("bash")
        if not bash_resolved:
            candidates_bash: list[Path] = []
            git_exe = shutil.which("git")
            if git_exe:
                git_parent = Path(git_exe).resolve().parent
                candidates_bash.append(git_parent.parent / "bin" / "bash.exe")
                candidates_bash.append(git_parent / "bash.exe")
            for env_root in (
                os.environ.get("ProgramFiles", r"C:\Program Files"),
                os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                os.environ.get("LOCALAPPDATA", ""),
            ):
                if env_root:
                    base_dir = Path(env_root)
                    candidates_bash.append(base_dir / "Git" / "bin" / "bash.exe")
                    candidates_bash.append(base_dir / "Programs" / "Git" / "bin" / "bash.exe")
            for candidate in candidates_bash:
                if candidate.is_file():
                    bash_resolved = str(candidate)
                    break
        if bash_resolved:
            found["bash"] = bash_resolved
        sh_resolved = shutil.which("sh")
        if sh_resolved:
            found["sh"] = sh_resolved
    return found


def _first_present(params: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in params and params[key] is not None:
            return params[key]
    return default


def _validate_string_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        raise ValueError(f"remote-exec: {field_name} must be an array of strings")
    return list(value)


def _validate_environment_map(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("remote-exec: environment must be an object mapping strings to strings")
    cleaned: dict[str, str] = {}
    for key, val in value.items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise ValueError("remote-exec: environment keys and values must be strings")
        cleaned[key] = val
    return cleaned


def _validate_stdin_bytes(value: Any) -> bytes | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("remote-exec: stdin_text must be a string")
    raw = value.encode("utf-8")
    if len(raw) > MAX_STDIN_BYTES:
        raise ValueError(f"remote-exec: stdin_text exceeds {MAX_STDIN_BYTES} bytes limit")
    return raw


def _validate_encoding(value: Any) -> str:
    if value is None:
        return "utf-8"
    if not isinstance(value, str) or not value.strip():
        raise ValueError("remote-exec: encoding must be a non-empty string")
    encoding = value.strip()
    try:
        b"".decode(encoding)
    except LookupError as problem:
        raise ValueError(f"remote-exec: unknown text encoding '{encoding}'") from problem
    return encoding


def _read_bounded_stream(pipe: Any, limit_bytes: int) -> tuple[bytes, int, bool]:
    chunks: list[bytes] = []
    kept = 0
    total = 0
    truncated = False
    try:
        while True:
            chunk = pipe.read(8192)
            if not chunk:
                break
            total += len(chunk)
            if kept < limit_bytes:
                remaining = limit_bytes - kept
                piece = chunk[:remaining]
                chunks.append(piece)
                kept += len(piece)
                if len(chunk) > remaining:
                    truncated = True
            else:
                truncated = True
    finally:
        try:
            pipe.close()
        except OSError:
            pass
    return b"".join(chunks), total, truncated


def _feed_stdin_and_close(pipe: Any, payload: bytes) -> None:
    try:
        if payload:
            pipe.write(payload)
            pipe.flush()
    except OSError:
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def _read_file_tail(path: Path, tail_bytes: int, encoding: str = "utf-8") -> tuple[str, int, bool]:
    if not path.is_file():
        return "", 0, False
    total_size = path.stat().st_size
    truncated = total_size > tail_bytes
    with path.open("rb") as handle:
        if truncated:
            handle.seek(max(0, total_size - tail_bytes))
        raw = handle.read(tail_bytes)
    return raw.decode(encoding, errors="replace"), total_size, truncated


def terminate_process_tree(process_pid: int, *, force: bool = True, kill_tree: bool = True) -> dict[str, Any]:
    if process_pid <= 4:
        raise ValueError(f"remote-exec: refusing to stop system PID {process_pid}")
    if process_pid == os.getpid():
        raise ValueError("remote-exec: refusing to stop the remote-exec-mcp server process itself")

    if sys.platform == "win32":
        args = ["taskkill", "/PID", str(process_pid)]
        if kill_tree:
            args.append("/T")
        if force:
            args.append("/F")
        result = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
            check=False,
        )
        stdout_text = result.stdout.decode("utf-8", errors="replace").strip()
        stderr_text = result.stderr.decode("utf-8", errors="replace").strip()
        return {
            "ok": result.returncode == 0,
            "process_pid": process_pid,
            "exit_code": result.returncode,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "force": force,
            "kill_tree": kill_tree,
        }

    sig = signal.SIGKILL if force else signal.SIGTERM
    if kill_tree and hasattr(os, "killpg"):
        try:
            pgid = os.getpgid(process_pid)
            if pgid != os.getpgid(os.getpid()):
                os.killpg(pgid, sig)
                return {"ok": True, "process_pid": process_pid, "force": force, "kill_tree": kill_tree}
        except ProcessLookupError:
            return {
                "ok": False,
                "process_pid": process_pid,
                "stderr": "Process not found",
                "force": force,
                "kill_tree": kill_tree,
            }
        except OSError:
            pass
    try:
        os.kill(process_pid, sig)
    except ProcessLookupError:
        return {
            "ok": False,
            "process_pid": process_pid,
            "stderr": "Process not found",
            "force": force,
            "kill_tree": kill_tree,
        }
    return {"ok": True, "process_pid": process_pid, "force": force, "kill_tree": kill_tree}


@dataclass
class TrackedBackgroundJob:
    job_key: str
    label: str
    command_preview: str
    shell_used: str
    working_directory: str
    process: subprocess.Popen[bytes]
    process_pid: int
    stdout_path: Path
    stderr_path: Path
    stdout_handle: Any
    stderr_handle: Any
    started_at_utc: str
    started_monotonic: float
    finished_at_utc: str | None = None
    exit_code: int | None = None

    def refresh(self) -> None:
        if self.exit_code is not None:
            return
        polled = self.process.poll()
        if polled is not None:
            self.exit_code = polled
            self.finished_at_utc = utc_now_iso()
            for handle in (self.stdout_handle, self.stderr_handle):
                try:
                    handle.flush()
                    handle.close()
                except OSError:
                    pass

    def summary_dict(self) -> dict[str, Any]:
        self.refresh()
        running = self.exit_code is None
        elapsed = time.monotonic() - self.started_monotonic
        return {
            "job_key": self.job_key,
            "label": self.label,
            "status": "running" if running else "exited",
            "process_pid": self.process_pid,
            "exit_code": self.exit_code,
            "shell": self.shell_used,
            "command_preview": self.command_preview,
            "working_directory": self.working_directory,
            "started_at_utc": self.started_at_utc,
            "finished_at_utc": self.finished_at_utc,
            "elapsed_seconds": round(elapsed, 3),
            "stdout_log": str(self.stdout_path),
            "stderr_log": str(self.stderr_path),
        }


class ExecutionEngine:
    def __init__(
        self,
        project_root: Path,
        runtime_dir: Path,
        *,
        instance_id: str | None = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
        max_concurrent_commands: int | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.runtime_dir = runtime_dir.resolve()
        self.instance_id = instance_id or f"pid-{os.getpid()}"
        self.max_workers = max(2, min(int(max_workers), 256))
        self.max_concurrent_commands = max(
            1,
            min(int(max_concurrent_commands if max_concurrent_commands is not None else self.max_workers), 256),
        )
        self.jobs_dir = self.runtime_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.started_monotonic = time.monotonic()
        self.started_at_utc = utc_now_iso()

        self._jobs: dict[str, TrackedBackgroundJob] = {}
        self._jobs_lock = threading.Lock()
        self._detached_processes: dict[int, subprocess.Popen[bytes]] = {}
        self._detached_lock = threading.Lock()

        self._command_slots = threading.BoundedSemaphore(self.max_concurrent_commands)
        self._active_sync_commands = 0
        self._sync_lock = threading.Lock()
        self._batch_pool = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="remote-exec-batch",
        )

    def shutdown(self) -> None:
        self._batch_pool.shutdown(wait=False, cancel_futures=True)

    def _prune_detached_processes(self) -> None:
        with self._detached_lock:
            finished_pids = [pid for pid, proc in self._detached_processes.items() if proc.poll() is not None]
            for pid in finished_pids:
                self._detached_processes.pop(pid, None)

    def resolve_working_directory(self, working_directory: str | None) -> Path:
        if working_directory is None or not str(working_directory).strip():
            return self.project_root
        candidate = Path(str(working_directory)).expanduser()
        if not candidate.is_absolute():
            candidate = self.project_root / candidate
        resolved = candidate.resolve()
        if not resolved.is_dir():
            raise ValueError(f"remote-exec: working_directory does not exist: {resolved}")
        return resolved

    def build_child_environment(self, overrides: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("REMOTE_EXEC_TOKEN", None)
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        if overrides:
            env.update(overrides)
        return env

    def build_invocation(
        self,
        *,
        command: str | None,
        executable: str | None,
        arguments: list[str],
        shell: str | None,
        working_directory: Path,
    ) -> tuple[list[str], str, str]:
        has_command = isinstance(command, str) and bool(command.strip())
        has_executable = isinstance(executable, str) and bool(executable.strip())
        if has_command and has_executable:
            raise ValueError("remote-exec: pass either 'command' or 'executable', not both")
        if not has_command and not has_executable:
            raise ValueError("remote-exec: pass 'command' (for shell) or 'executable' (for direct spawn)")

        shells = discover_available_shells()

        if has_executable:
            if shell is not None and shell not in ("direct", "auto"):
                raise ValueError("remote-exec: 'executable' uses shell='direct'")
            assert executable is not None
            resolved_exe = self._resolve_executable(executable, working_directory)
            argv = [resolved_exe, *arguments]
            preview = " ".join([resolved_exe, *arguments])
            return argv, "direct", preview

        assert command is not None
        if arguments:
            raise ValueError("remote-exec: 'arguments' is only valid with 'executable', not 'command'")
        chosen_shell = (shell or "").strip().lower()
        if not chosen_shell or chosen_shell == "auto":
            preference = ("pwsh", "powershell", "cmd", "bash", "sh") if sys.platform == "win32" else ("bash", "zsh", "sh", "pwsh")
            for candidate in preference:
                if candidate in shells:
                    chosen_shell = candidate
                    break
            else:
                raise RuntimeError("remote-exec: no supported command shell found on PATH")

        valid_shells = ("pwsh", "powershell", "cmd", "bash", "sh", "zsh")
        if chosen_shell not in valid_shells:
            raise ValueError(
                f"remote-exec: unsupported shell '{chosen_shell}' (use pwsh, powershell, cmd, bash, sh, zsh, auto, or direct)"
            )
        shell_exe = shells.get(chosen_shell)
        if not shell_exe:
            raise ValueError(f"remote-exec: shell '{chosen_shell}' is not installed on this host")

        if chosen_shell in ("pwsh", "powershell"):
            wrapped = f"[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); {command}"
            argv = [shell_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped]
        elif chosen_shell == "cmd":
            argv = [shell_exe, "/d", "/s", "/c", command]
        else:
            argv = [shell_exe, "-c", command]
        return argv, chosen_shell, command

    def _resolve_executable(self, target: str, working_directory: Path) -> str:
        raw_path = Path(target).expanduser()
        if raw_path.is_absolute():
            if raw_path.exists():
                return str(raw_path)
            raise ValueError(f"remote-exec: executable not found: {raw_path}")
        if any(sep in target for sep in ("/", "\\")):
            relative = (working_directory / raw_path).resolve()
            if relative.exists():
                return str(relative)
            raise ValueError(f"remote-exec: executable not found: {relative}")
        found = shutil.which(target)
        if found:
            return found
        relative = (working_directory / target).resolve()
        if relative.exists():
            return str(relative)
        raise ValueError(f"remote-exec: executable '{target}' was not found on PATH or in {working_directory}")

    def host_status(self, *, running_instances_count: int | None = None) -> dict[str, Any]:
        with self._jobs_lock:
            active_bg = 0
            total_bg = len(self._jobs)
            for job in self._jobs.values():
                job.refresh()
                if job.exit_code is None:
                    active_bg += 1
        with self._sync_lock:
            active_sync = self._active_sync_commands

        payload: dict[str, Any] = {
            "ok": True,
            "instance_id": self.instance_id,
            "hostname": socket.gethostname(),
            "platform": platform.platform(),
            "architecture": platform.machine(),
            "python_version": platform.python_version(),
            "username": getpass.getuser(),
            "server_pid": os.getpid(),
            "project_root": str(self.project_root),
            "logs_directory": str(self.runtime_dir),
            "available_shells": discover_available_shells(),
            "active_sync_commands": active_sync,
            "active_background_commands": active_bg,
            "total_background_commands": total_bg,
            "max_workers": self.max_workers,
            "max_concurrent_commands": self.max_concurrent_commands,
            "started_at_utc": self.started_at_utc,
            "uptime_seconds": round(time.monotonic() - self.started_monotonic, 2),
        }
        if running_instances_count is not None:
            payload["running_instances_count"] = running_instances_count
        return payload

    def run_command(self, params: dict[str, Any]) -> dict[str, Any]:
        command = params.get("command")
        executable = params.get("executable")
        arguments = _validate_string_list(_first_present(params, "arguments", "args"), "arguments")
        shell = params.get("shell")
        working_directory = self.resolve_working_directory(_first_present(params, "working_directory", "cwd"))
        env_overrides = _validate_environment_map(_first_present(params, "environment", "env"))
        stdin_bytes = _validate_stdin_bytes(_first_present(params, "stdin_text", "stdin"))
        encoding = _validate_encoding(params.get("encoding"))

        timeout_raw = _first_present(params, "timeout_seconds", "timeout", default=DEFAULT_TIMEOUT_SECONDS)
        if (
            isinstance(timeout_raw, bool)
            or not isinstance(timeout_raw, (int, float))
            or timeout_raw <= 0
            or timeout_raw > MAX_TIMEOUT_SECONDS
        ):
            raise ValueError(f"remote-exec: timeout_seconds must be between 0 and {MAX_TIMEOUT_SECONDS}")
        timeout_seconds = float(timeout_raw)

        max_output_raw = params.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
        if (
            isinstance(max_output_raw, bool)
            or not isinstance(max_output_raw, int)
            or max_output_raw < 256
            or max_output_raw > MAX_OUTPUT_BYTES_LIMIT
        ):
            raise ValueError(
                f"remote-exec: max_output_bytes must be an integer between 256 and {MAX_OUTPUT_BYTES_LIMIT}"
            )

        argv, shell_used, preview = self.build_invocation(
            command=command,
            executable=executable,
            arguments=arguments,
            shell=shell,
            working_directory=working_directory,
        )
        child_env = self.build_child_environment(env_overrides)

        with self._command_slots:
            with self._sync_lock:
                self._active_sync_commands += 1
            try:
                started = time.monotonic()
                popen_kwargs: dict[str, Any] = {
                    "cwd": str(working_directory),
                    "env": child_env,
                    "stdin": subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                }
                if sys.platform == "win32":
                    popen_kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
                else:
                    popen_kwargs["start_new_session"] = True

                proc = subprocess.Popen(argv, **popen_kwargs)
                stdout_result: list[Any] = [b"", 0, False]
                stderr_result: list[Any] = [b"", 0, False]

                def drain(stream: Any, target_slot: list[Any]) -> None:
                    target_slot[:] = list(_read_bounded_stream(stream, max_output_raw))

                stdout_thread = threading.Thread(target=drain, args=(proc.stdout, stdout_result), daemon=True)
                stderr_thread = threading.Thread(target=drain, args=(proc.stderr, stderr_result), daemon=True)
                stdout_thread.start()
                stderr_thread.start()

                stdin_thread: threading.Thread | None = None
                if stdin_bytes is not None and proc.stdin is not None:
                    stdin_thread = threading.Thread(
                        target=_feed_stdin_and_close,
                        args=(proc.stdin, stdin_bytes),
                        daemon=True,
                    )
                    stdin_thread.start()

                timed_out = False
                try:
                    exit_code = proc.wait(timeout=timeout_seconds)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    terminate_process_tree(proc.pid, force=True, kill_tree=True)
                    try:
                        exit_code = proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        exit_code = proc.wait(timeout=5)

                stdout_thread.join(timeout=5)
                stderr_thread.join(timeout=5)
                if stdin_thread is not None:
                    stdin_thread.join(timeout=2)
                duration_ms = round((time.monotonic() - started) * 1000.0, 2)

                return {
                    "ok": (not timed_out) and exit_code == 0,
                    "timed_out": timed_out,
                    "exit_code": exit_code,
                    "process_pid": proc.pid,
                    "shell": shell_used,
                    "command_preview": preview,
                    "working_directory": str(working_directory),
                    "duration_ms": duration_ms,
                    "stdout": stdout_result[0].decode(encoding, errors="replace"),
                    "stderr": stderr_result[0].decode(encoding, errors="replace"),
                    "stdout_total_bytes": stdout_result[1],
                    "stderr_total_bytes": stderr_result[1],
                    "stdout_truncated": stdout_result[2],
                    "stderr_truncated": stderr_result[2],
                }
            finally:
                with self._sync_lock:
                    self._active_sync_commands -= 1

    def run_commands_parallel(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_commands = params.get("commands")
        if not isinstance(raw_commands, list) or not raw_commands:
            raise ValueError("remote-exec: commands must be a non-empty array of command objects")
        if len(raw_commands) > MAX_PARALLEL_BATCH_ITEMS:
            raise ValueError(f"remote-exec: commands batch exceeds maximum of {MAX_PARALLEL_BATCH_ITEMS} items")
        for idx, item in enumerate(raw_commands):
            if not isinstance(item, dict):
                raise ValueError(f"remote-exec: commands[{idx}] must be an object")

        fail_fast = bool(params.get("fail_fast", False))
        default_cwd = _first_present(params, "working_directory", "cwd")
        max_parallel_raw = params.get("max_parallel")
        if max_parallel_raw is None:
            max_parallel = min(len(raw_commands), self.max_concurrent_commands)
        else:
            if (
                isinstance(max_parallel_raw, bool)
                or not isinstance(max_parallel_raw, int)
                or max_parallel_raw < 1
                or max_parallel_raw > MAX_PARALLEL_BATCH_ITEMS
            ):
                raise ValueError(f"remote-exec: max_parallel must be an integer between 1 and {MAX_PARALLEL_BATCH_ITEMS}")
            max_parallel = min(max_parallel_raw, len(raw_commands), self.max_concurrent_commands)

        started = time.monotonic()
        results: list[dict[str, Any] | None] = [None] * len(raw_commands)

        def execute_one(index: int, spec: dict[str, Any]) -> dict[str, Any]:
            label = str(spec.get("label", "")).strip() or f"cmd-{index + 1}"
            effective_spec = dict(spec)
            if (
                default_cwd is not None
                and "working_directory" not in effective_spec
                and "cwd" not in effective_spec
            ):
                effective_spec["working_directory"] = default_cwd
            try:
                report = self.run_command(effective_spec)
            except Exception as problem:
                return {"index": index, "label": label, "ok": False, "error": str(problem)}
            report["index"] = index
            report["label"] = label
            return report

        next_index = 0
        in_flight: dict[Future[dict[str, Any]], int] = {}
        stop_submitting = False

        while next_index < len(raw_commands) or in_flight:
            while not stop_submitting and next_index < len(raw_commands) and len(in_flight) < max_parallel:
                idx = next_index
                next_index += 1
                fut = self._batch_pool.submit(execute_one, idx, raw_commands[idx])
                in_flight[fut] = idx

            if not in_flight:
                break

            done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
            for fut in done:
                idx = in_flight.pop(fut)
                try:
                    entry = fut.result()
                except Exception as problem:
                    label = str(raw_commands[idx].get("label", "")).strip() or f"cmd-{idx + 1}"
                    entry = {"index": idx, "label": label, "ok": False, "error": str(problem)}
                results[idx] = entry
                if fail_fast and not entry.get("ok", False):
                    stop_submitting = True

        skipped_count = 0
        final_results: list[dict[str, Any]] = []
        succeeded_count = 0
        failed_count = 0
        for idx, entry in enumerate(results):
            if entry is None:
                skipped_count += 1
                label = str(raw_commands[idx].get("label", "")).strip() or f"cmd-{idx + 1}"
                final_results.append(
                    {"index": idx, "label": label, "ok": False, "skipped": True, "reason": "fail_fast triggered"}
                )
            else:
                if entry.get("ok", False):
                    succeeded_count += 1
                else:
                    failed_count += 1
                final_results.append(entry)

        total_duration_ms = round((time.monotonic() - started) * 1000.0, 2)
        return {
            "ok": failed_count == 0 and skipped_count == 0,
            "total_count": len(raw_commands),
            "succeeded_count": succeeded_count,
            "failed_count": failed_count,
            "skipped_count": skipped_count,
            "max_parallel": max_parallel,
            "fail_fast": fail_fast,
            "total_duration_ms": total_duration_ms,
            "results": final_results,
        }

    def start_background_command(self, params: dict[str, Any]) -> dict[str, Any]:
        command = params.get("command")
        executable = params.get("executable")
        arguments = _validate_string_list(_first_present(params, "arguments", "args"), "arguments")
        shell = params.get("shell")
        label = str(params.get("label", "")).strip() or "background-command"
        working_directory = self.resolve_working_directory(_first_present(params, "working_directory", "cwd"))
        env_overrides = _validate_environment_map(_first_present(params, "environment", "env"))
        stdin_bytes = _validate_stdin_bytes(_first_present(params, "stdin_text", "stdin"))

        argv, shell_used, preview = self.build_invocation(
            command=command,
            executable=executable,
            arguments=arguments,
            shell=shell,
            working_directory=working_directory,
        )
        child_env = self.build_child_environment(env_overrides)

        stamp = time.strftime("%Y%m%d-%H%M%S")
        job_key = f"job-{stamp}-p{os.getpid()}-{uuid.uuid4().hex[:6]}"
        job_folder = self.jobs_dir / job_key
        job_folder.mkdir(parents=True, exist_ok=False)
        stdout_path = job_folder / "stdout.log"
        stderr_path = job_folder / "stderr.log"
        stdout_handle = stdout_path.open("wb")
        stderr_handle = stderr_path.open("wb")

        popen_kwargs: dict[str, Any] = {
            "cwd": str(working_directory),
            "env": child_env,
            "stdin": subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
            "stdout": stdout_handle,
            "stderr": stderr_handle,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen(argv, **popen_kwargs)
        except Exception:
            stdout_handle.close()
            stderr_handle.close()
            raise

        if stdin_bytes is not None and proc.stdin is not None:
            threading.Thread(target=_feed_stdin_and_close, args=(proc.stdin, stdin_bytes), daemon=True).start()

        started_utc = utc_now_iso()
        job = TrackedBackgroundJob(
            job_key=job_key,
            label=label,
            command_preview=preview,
            shell_used=shell_used,
            working_directory=str(working_directory),
            process=proc,
            process_pid=proc.pid,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            stdout_handle=stdout_handle,
            stderr_handle=stderr_handle,
            started_at_utc=started_utc,
            started_monotonic=time.monotonic(),
        )
        with self._jobs_lock:
            self._jobs[job_key] = job

        meta = {
            "job_key": job_key,
            "instance_id": self.instance_id,
            "server_pid": os.getpid(),
            "label": label,
            "process_pid": proc.pid,
            "shell": shell_used,
            "command_preview": preview,
            "working_directory": str(working_directory),
            "environment_keys": redact_environment_keys(env_overrides),
            "started_at_utc": started_utc,
        }
        try:
            (job_folder / "meta.json").write_text(
                json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
                newline="\n",
            )
        except OSError:
            pass

        payload = job.summary_dict()
        payload["ok"] = True
        return payload

    def get_background_command(self, params: dict[str, Any]) -> dict[str, Any]:
        job_key = str(params.get("job_key", "")).strip()
        if not job_key:
            raise ValueError("remote-exec: job_key is required")
        tail_raw = params.get("tail_bytes", DEFAULT_TAIL_BYTES)
        if (
            isinstance(tail_raw, bool)
            or not isinstance(tail_raw, int)
            or tail_raw < 256
            or tail_raw > MAX_TAIL_BYTES_LIMIT
        ):
            raise ValueError(f"remote-exec: tail_bytes must be an integer between 256 and {MAX_TAIL_BYTES_LIMIT}")

        wait_raw = params.get("wait_seconds", 0.0)
        if (
            isinstance(wait_raw, bool)
            or not isinstance(wait_raw, (int, float))
            or wait_raw < 0
            or wait_raw > MAX_WAIT_SECONDS
        ):
            raise ValueError(f"remote-exec: wait_seconds must be between 0 and {MAX_WAIT_SECONDS}")
        wait_seconds = float(wait_raw)
        encoding = _validate_encoding(params.get("encoding"))

        with self._jobs_lock:
            job = self._jobs.get(job_key)
        if job is None:
            raise ValueError(f"remote-exec: unknown job_key '{job_key}'")

        if wait_seconds > 0:
            deadline = time.monotonic() + wait_seconds
            while True:
                job.refresh()
                if job.exit_code is not None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    job.process.wait(timeout=min(0.25, remaining))
                except subprocess.TimeoutExpired:
                    pass

        payload = job.summary_dict()
        stdout_text, stdout_bytes, stdout_truncated = _read_file_tail(job.stdout_path, tail_raw, encoding)
        stderr_text, stderr_bytes, stderr_truncated = _read_file_tail(job.stderr_path, tail_raw, encoding)
        payload.update(
            ok=True,
            stdout_tail=stdout_text,
            stderr_tail=stderr_text,
            stdout_total_bytes=stdout_bytes,
            stderr_total_bytes=stderr_bytes,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
        )
        return payload

    def list_background_commands(self, params: dict[str, Any]) -> dict[str, Any]:
        include_finished = bool(params.get("include_finished", True))
        with self._jobs_lock:
            jobs_snapshot = list(self._jobs.values())
        entries = [job.summary_dict() for job in jobs_snapshot]
        if not include_finished:
            entries = [entry for entry in entries if entry["status"] == "running"]
        return {"ok": True, "count": len(entries), "jobs": entries}

    def stop_background_command(self, params: dict[str, Any]) -> dict[str, Any]:
        job_key = str(params.get("job_key", "")).strip()
        if not job_key:
            raise ValueError("remote-exec: job_key is required")
        force = bool(params.get("force", False))
        kill_tree = bool(params.get("kill_tree", True))

        with self._jobs_lock:
            job = self._jobs.get(job_key)
        if job is None:
            raise ValueError(f"remote-exec: unknown job_key '{job_key}'")

        job.refresh()
        if job.exit_code is not None:
            payload = job.summary_dict()
            payload.update(ok=True, already_exited=True)
            return payload

        stop_report = terminate_process_tree(job.process_pid, force=force, kill_tree=kill_tree)
        try:
            job.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if not force:
                terminate_process_tree(job.process_pid, force=True, kill_tree=kill_tree)
                try:
                    job.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        job.refresh()
        payload = job.summary_dict()
        payload.update(ok=job.exit_code is not None or stop_report.get("ok", False), stop_report=stop_report)
        return payload

    def launch_application(self, params: dict[str, Any]) -> dict[str, Any]:
        target = str(params.get("target", "")).strip()
        if not target:
            raise ValueError("remote-exec: target is required")
        arguments = _validate_string_list(_first_present(params, "arguments", "args"), "arguments")
        working_directory = self.resolve_working_directory(_first_present(params, "working_directory", "cwd"))
        env_overrides = _validate_environment_map(_first_present(params, "environment", "env"))

        window_style = str(params.get("window_style", "normal")).strip().lower()
        if window_style not in WINDOW_STYLE_TO_WIN32:
            raise ValueError("remote-exec: window_style must be one of normal, minimized, maximized, hidden")

        requested_mode = str(params.get("launch_mode", "process")).strip().lower()
        if requested_mode not in ("process", "shell_open"):
            raise ValueError("remote-exec: launch_mode must be 'process' or 'shell_open'")

        effective_mode = requested_mode
        lower_target = target.lower()
        if effective_mode == "process" and (
            lower_target.endswith(".lnk")
            or lower_target.startswith("http://")
            or lower_target.startswith("https://")
            or Path(target).is_dir()
        ):
            effective_mode = "shell_open"

        if effective_mode == "shell_open":
            return self._launch_via_shell_open(
                target=target,
                arguments=arguments,
                working_directory=working_directory,
                window_style=window_style,
                env_overrides=env_overrides,
            )

        resolved_target = self._resolve_executable(target, working_directory)
        child_env = self.build_child_environment(env_overrides)

        suffix = Path(resolved_target).suffix.lower()
        if sys.platform == "win32" and suffix in (".bat", ".cmd"):
            cmd_exe = shutil.which("cmd") or "cmd.exe"
            argv = [cmd_exe, "/c", resolved_target, *arguments]
        else:
            argv = [resolved_target, *arguments]

        popen_kwargs: dict[str, Any] = {
            "cwd": str(working_directory),
            "env": child_env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if sys.platform == "win32":
            startup_info = subprocess.STARTUPINFO()
            startup_info.dwFlags |= STARTF_USESHOWWINDOW
            startup_info.wShowWindow = WINDOW_STYLE_TO_WIN32[window_style]
            popen_kwargs["startupinfo"] = startup_info
            flags = CREATE_NEW_PROCESS_GROUP
            flags |= CREATE_NO_WINDOW if window_style == "hidden" else CREATE_NEW_CONSOLE
            popen_kwargs["creationflags"] = flags
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(argv, **popen_kwargs)
        self._prune_detached_processes()
        with self._detached_lock:
            self._detached_processes[proc.pid] = proc
        return {
            "ok": True,
            "process_pid": proc.pid,
            "target": target,
            "resolved_target": resolved_target,
            "arguments": arguments,
            "effective_launch_mode": "process",
            "window_style": window_style,
            "working_directory": str(working_directory),
        }

    def _launch_via_shell_open(
        self,
        *,
        target: str,
        arguments: list[str],
        working_directory: Path,
        window_style: str,
        env_overrides: dict[str, str],
    ) -> dict[str, Any]:
        if sys.platform != "win32":
            opener = shutil.which("open") if sys.platform == "darwin" else shutil.which("xdg-open")
            if not opener:
                raise RuntimeError("remote-exec: shell_open requires 'open' (macOS) or 'xdg-open' (Linux)")
            argv = [opener, target, *arguments]
            proc = subprocess.Popen(
                argv,
                cwd=str(working_directory),
                env=self.build_child_environment(env_overrides),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            return {
                "ok": True,
                "process_pid": proc.pid,
                "target": target,
                "arguments": arguments,
                "effective_launch_mode": "shell_open",
                "window_style": window_style,
                "working_directory": str(working_directory),
            }

        shells = discover_available_shells()
        ps_exe = shells.get("pwsh") or shells.get("powershell")
        if not ps_exe:
            raise RuntimeError("remote-exec: PowerShell is required for shell_open on Windows")

        spec = {
            "target": target,
            "argument_string": subprocess.list2cmdline(arguments) if arguments else "",
            "working_directory": str(working_directory),
            "window_style": WINDOW_STYLE_TO_POWERSHELL[window_style],
        }
        ps_script = (
            "$ErrorActionPreference = 'Stop';"
            "$spec = $env:REMOTE_EXEC_LAUNCH_SPEC | ConvertFrom-Json;"
            "$params = @{ FilePath = $spec.target; WorkingDirectory = $spec.working_directory; "
            "WindowStyle = $spec.window_style; PassThru = $true };"
            "if ($spec.argument_string) { $params.ArgumentList = $spec.argument_string };"
            "$proc = Start-Process @params;"
            "$out = @{ ok = $true; process_pid = $(if ($proc) { [int]$proc.Id } else { $null }) };"
            "$out | ConvertTo-Json -Compress"
        )
        child_env = self.build_child_environment(env_overrides)
        child_env["REMOTE_EXEC_LAUNCH_SPEC"] = json.dumps(spec)

        completed = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            creationflags=CREATE_NO_WINDOW,
            timeout=30,
            check=False,
        )
        if completed.returncode != 0:
            err = completed.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"remote-exec: shell_open failed: {err or f'exit {completed.returncode}'}")

        raw_out = completed.stdout.decode("utf-8", errors="replace").strip()
        parsed = json.loads(raw_out) if raw_out else {}
        return {
            "ok": True,
            "process_pid": parsed.get("process_pid"),
            "target": target,
            "arguments": arguments,
            "effective_launch_mode": "shell_open",
            "window_style": window_style,
            "working_directory": str(working_directory),
        }

    def list_running_processes(self, params: dict[str, Any]) -> dict[str, Any]:
        name_filter = str(params.get("name_filter", "")).strip()
        limit_raw = params.get("limit", 50)
        if isinstance(limit_raw, bool) or not isinstance(limit_raw, int) or limit_raw < 1 or limit_raw > 500:
            raise ValueError("remote-exec: limit must be an integer between 1 and 500")

        if sys.platform != "win32":
            return self._list_running_processes_posix(name_filter, limit_raw)

        shells = discover_available_shells()
        ps_exe = shells.get("pwsh") or shells.get("powershell")
        if not ps_exe:
            raise RuntimeError("remote-exec: PowerShell is required for list_running_processes on Windows")

        ps_script = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false);"
            "$needle = $env:REMOTE_EXEC_PROC_FILTER;"
            "$limit = [int]$env:REMOTE_EXEC_PROC_LIMIT;"
            "$rows = Get-Process | ForEach-Object {"
            "  $exePath = $null; try { $exePath = $_.Path } catch {};"
            "  [pscustomobject]@{"
            "    process_pid = [int]$_.Id;"
            "    process_name = $_.ProcessName;"
            "    window_title = $_.MainWindowTitle;"
            "    memory_mb = [math]::Round($_.WorkingSet64 / 1MB, 2);"
            "    executable_path = $exePath"
            "  }"
            "};"
            "if ($needle) {"
            "  $rows = $rows | Where-Object {"
            "    ($_.process_name -like ('*' + $needle + '*')) -or ($_.window_title -like ('*' + $needle + '*'))"
            "  }"
            "};"
            "$sorted = @($rows | Sort-Object -Property memory_mb -Descending | Select-Object -First $limit);"
            "ConvertTo-Json -InputObject $sorted -Compress"
        )
        child_env = self.build_child_environment(
            {"REMOTE_EXEC_PROC_FILTER": name_filter, "REMOTE_EXEC_PROC_LIMIT": str(limit_raw)}
        )
        completed = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            creationflags=CREATE_NO_WINDOW,
            timeout=20,
            check=False,
        )
        if completed.returncode != 0:
            err = completed.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"remote-exec: process listing failed: {err}")

        raw_out = completed.stdout.decode("utf-8", errors="replace").strip()
        processes = json.loads(raw_out) if raw_out else []
        if isinstance(processes, dict):
            processes = [processes]
        return {
            "ok": True,
            "name_filter": name_filter or None,
            "count": len(processes),
            "processes": processes,
        }

    def _list_running_processes_posix(self, name_filter: str, limit: int) -> dict[str, Any]:
        ps_exe = shutil.which("ps")
        if not ps_exe:
            raise RuntimeError("remote-exec: 'ps' command not found on PATH")
        completed = subprocess.run(
            [ps_exe, "-eo", "pid=,rss=,comm=,args="],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
        if completed.returncode != 0:
            err = completed.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"remote-exec: ps failed: {err}")

        needle = name_filter.lower()
        rows: list[dict[str, Any]] = []
        for raw_line in completed.stdout.decode("utf-8", errors="replace").splitlines():
            parts = raw_line.strip().split(None, 3)
            if len(parts) < 3:
                continue
            try:
                pid_val = int(parts[0])
                rss_kb = int(parts[1])
            except ValueError:
                continue
            proc_name = parts[2]
            cmd_args = parts[3] if len(parts) > 3 else proc_name
            if needle and needle not in proc_name.lower() and needle not in cmd_args.lower():
                continue
            rows.append(
                {
                    "process_pid": pid_val,
                    "process_name": proc_name,
                    "window_title": "",
                    "memory_mb": round(rss_kb / 1024.0, 2),
                    "executable_path": cmd_args,
                }
            )
        rows.sort(key=lambda item: item["memory_mb"], reverse=True)
        limited = rows[:limit]
        return {
            "ok": True,
            "name_filter": name_filter or None,
            "count": len(limited),
            "processes": limited,
        }

    def stop_process_by_pid(self, params: dict[str, Any]) -> dict[str, Any]:
        pid_raw = params.get("process_pid")
        if not isinstance(pid_raw, int) or isinstance(pid_raw, bool):
            raise ValueError("remote-exec: process_pid must be an integer")
        force = bool(params.get("force", False))
        kill_tree = bool(params.get("kill_tree", False))
        report = terminate_process_tree(pid_raw, force=force, kill_tree=kill_tree)
        with self._detached_lock:
            tracked = self._detached_processes.get(pid_raw)
        if tracked is not None:
            try:
                tracked.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            self._prune_detached_processes()
        return report
