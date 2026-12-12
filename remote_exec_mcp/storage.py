from __future__ import annotations

import ctypes
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
import tomllib
from typing import Any

if sys.platform == "win32":
    from ctypes import wintypes


TOKEN_PREFIX = "rxmcp_"
CRYPTPROTECT_UI_FORBIDDEN = 0x01
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
LOCK_STALE_SECONDS = 15.0

PROJECT_CONFIG_FILENAME = ".remote-exec-mcp.json"

PROJECT_MARKERS = (
    ".git",
    PROJECT_CONFIG_FILENAME,
    "Cargo.toml",
    "package.json",
    "pyproject.toml",
    "go.mod",
    "Makefile",
    "CMakeLists.txt",
    "composer.json",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "Gemfile",
    "mix.exs",
    ".cargo",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sanitize_slug(raw: str, fallback: str = "instance") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-._")
    if not cleaned:
        return fallback
    return cleaned[:48]


def _has_project_marker(directory: Path) -> bool:
    for marker in PROJECT_MARKERS:
        if (directory / marker).exists():
            return True
    try:
        for child in directory.iterdir():
            if child.suffix.lower() in (".sln", ".csproj", ".uproject"):
                return True
    except OSError:
        pass
    return False


def detect_project_root(script_path: Path | None, explicit_root: str | None = None) -> Path:
    chosen = explicit_root or os.environ.get("REMOTE_EXEC_PROJECT_ROOT", "").strip()
    if chosen:
        return Path(chosen).expanduser().resolve()

    if script_path is None:
        return Path.cwd().resolve()

    resolved_script = script_path.resolve()
    parent_dir = resolved_script.parent

    if (
        len(resolved_script.parents) >= 4
        and parent_dir.name.lower() == "remote-exec-mcp"
        and resolved_script.parents[1].name == "build"
        and resolved_script.parents[2].name == "tools"
    ):
        return resolved_script.parents[3]

    if (
        len(resolved_script.parents) >= 3
        and parent_dir.name.lower() == "remote-exec-mcp"
        and resolved_script.parents[1].name.lower() in ("tools", "scripts", "mcp", "dev")
    ):
        candidate = resolved_script.parents[2]
        if candidate != candidate.parent:
            return candidate

    if len(resolved_script.parents) >= 2 and parent_dir.name.lower() == "remote-exec-mcp":
        candidate = resolved_script.parents[1]
        if candidate != candidate.parent and _has_project_marker(candidate):
            return candidate

    return Path.cwd().resolve()


def _cargo_target_dir(project_root: Path) -> Path | None:
    cargo_config = project_root / ".cargo" / "config.toml"
    if not cargo_config.is_file():
        return None
    try:
        parsed = tomllib.loads(cargo_config.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    build_section = parsed.get("build")
    if not isinstance(build_section, dict):
        return None
    target_dir_value = build_section.get("target-dir")
    if not isinstance(target_dir_value, str) or not target_dir_value.strip():
        return None
    target_path = Path(target_dir_value)
    if not target_path.is_absolute():
        target_path = project_root / target_path
    return target_path.resolve()


def load_project_config(project_root: Path) -> dict[str, Any]:
    config_path = project_root / PROJECT_CONFIG_FILENAME
    if not config_path.is_file():
        return {}
    try:
        parsed = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def resolve_project_logs_dir(project_root: Path, explicit_logs_dir: str | None = None) -> Path:
    chosen = explicit_logs_dir or os.environ.get("REMOTE_EXEC_LOGS_DIR", "").strip()
    if not chosen:
        project_cfg = load_project_config(project_root)
        cfg_logs = project_cfg.get("logs_dir")
        if isinstance(cfg_logs, str) and cfg_logs.strip():
            cfg_path = Path(cfg_logs.strip()).expanduser()
            if not cfg_path.is_absolute():
                cfg_path = project_root / cfg_path
            chosen = str(cfg_path)

    if chosen:
        base = Path(chosen).expanduser().resolve()
        return base if base.name == "remote-exec-mcp" else base / "remote-exec-mcp"

    cargo_target = _cargo_target_dir(project_root)
    if cargo_target is not None:
        return cargo_target / "logs" / "remote-exec-mcp"

    return project_root / "logs" / "remote-exec-mcp"


def resolve_global_registry_dir(explicit_registry_dir: str | None = None) -> Path:
    chosen = explicit_registry_dir or os.environ.get("REMOTE_EXEC_REGISTRY_DIR", "").strip()
    if chosen:
        return Path(chosen).expanduser().resolve()

    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "remote-exec-mcp" / "instances"
        return Path.home() / "AppData" / "Local" / "remote-exec-mcp" / "instances"

    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return Path(xdg_state) / "remote-exec-mcp" / "instances"
    return Path.home() / ".local" / "state" / "remote-exec-mcp" / "instances"


def ensure_runtime_directory(runtime_dir: Path) -> None:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    (runtime_dir / "jobs").mkdir(parents=True, exist_ok=True)
    (runtime_dir / "instances").mkdir(parents=True, exist_ok=True)
    gitignore_path = runtime_dir / ".gitignore"
    if not gitignore_path.exists():
        try:
            fd = os.open(str(gitignore_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("# Auto-generated by remote-exec-mcp: never commit tokens or execution logs.\n*\n")


def is_process_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.GetLastError() == 5
        try:
            exit_code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _write_bytes_atomic(target_path: Path, payload: bytes, *, restrict_posix: bool = False) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = target_path.parent / f"{target_path.name}.{os.getpid()}.{secrets.token_hex(4)}.part"
    try:
        staging_path.write_bytes(payload)
        if restrict_posix and sys.platform != "win32":
            os.chmod(staging_path, 0o600)
        for attempt in range(10):
            try:
                os.replace(staging_path, target_path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if staging_path.exists():
            try:
                staging_path.unlink()
            except OSError:
                pass


class _CrossProcessLock:
    def __init__(self, lock_path: Path, timeout_seconds: float = 10.0) -> None:
        self.lock_path = lock_path
        self.timeout_seconds = timeout_seconds
        self._fd: int | None = None

    def __enter__(self) -> _CrossProcessLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                self._fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.write(self._fd, f"{os.getpid()}\n".encode("ascii"))
                return self
            except FileExistsError:
                try:
                    age = time.time() - self.lock_path.stat().st_mtime
                    if age > LOCK_STALE_SECONDS:
                        self.lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"remote-exec: timed out waiting for lock {self.lock_path}")
                time.sleep(0.02)

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        try:
            self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass


if sys.platform == "win32":
    class _DpapiBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]


def _win32_dpapi_functions():
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DpapiBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DpapiBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DpapiBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DpapiBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DpapiBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DpapiBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def dpapi_protect(plain_bytes: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only available on Windows")
    crypt32, kernel32 = _win32_dpapi_functions()
    source_buffer = ctypes.create_string_buffer(plain_bytes, len(plain_bytes))
    input_blob = _DpapiBlob(len(plain_bytes), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_char)))
    output_blob = _DpapiBlob()
    succeeded = crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        "remote-exec-mcp bearer token",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    if not succeeded:
        raise OSError(f"CryptProtectData failed with Win32 error {ctypes.GetLastError()}")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        if output_blob.pbData:
            kernel32.LocalFree(output_blob.pbData)


def dpapi_unprotect(cipher_bytes: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only available on Windows")
    crypt32, kernel32 = _win32_dpapi_functions()
    source_buffer = ctypes.create_string_buffer(cipher_bytes, len(cipher_bytes))
    input_blob = _DpapiBlob(len(cipher_bytes), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_char)))
    output_blob = _DpapiBlob()
    succeeded = crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    if not succeeded:
        raise OSError(f"CryptUnprotectData failed with Win32 error {ctypes.GetLastError()}")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        if output_blob.pbData:
            kernel32.LocalFree(output_blob.pbData)


class BearerTokenStore:
    def __init__(
        self,
        runtime_dir: Path,
        *,
        env_override: str | None = None,
        token_scope: str = "project",
        instance_slug: str | None = None,
    ) -> None:
        if token_scope not in ("project", "instance"):
            raise ValueError("remote-exec: token_scope must be 'project' or 'instance'")
        self.runtime_dir = runtime_dir
        self.token_scope = token_scope
        self._env_override = env_override if env_override is not None else os.environ.get("REMOTE_EXEC_TOKEN", "").strip()
        ext = "dpapi" if sys.platform == "win32" else "secret"
        if token_scope == "instance":
            slug = sanitize_slug(instance_slug or f"pid-{os.getpid()}", fallback="instance")
            self.token_file = runtime_dir / "instances" / f"{slug}.token.{ext}"
        else:
            self.token_file = runtime_dir / f"token.{ext}"
        self._lock_file = self.token_file.with_suffix(self.token_file.suffix + ".lock")
        self._active_token: str | None = None
        self._loaded_mtime_ns: int | None = None
        self._lock = threading.Lock()

    def _generate_token(self) -> str:
        return TOKEN_PREFIX + secrets.token_urlsafe(32)

    def _write_token_file(self, token_value: str) -> None:
        ensure_runtime_directory(self.runtime_dir)
        plain_bytes = token_value.encode("utf-8")
        payload = dpapi_protect(plain_bytes) if sys.platform == "win32" else plain_bytes
        _write_bytes_atomic(self.token_file, payload, restrict_posix=True)
        try:
            self._loaded_mtime_ns = self.token_file.stat().st_mtime_ns
        except OSError:
            self._loaded_mtime_ns = None

    def _read_token_file(self) -> tuple[str, int]:
        stat_before = self.token_file.stat()
        raw_bytes = self.token_file.read_bytes()
        plain_bytes = dpapi_unprotect(raw_bytes) if sys.platform == "win32" else raw_bytes
        token_value = plain_bytes.decode("utf-8").strip()
        if not token_value:
            raise ValueError(f"Stored token file is empty: {self.token_file}")
        return token_value, stat_before.st_mtime_ns

    def load_or_create(self) -> tuple[str, bool, str]:
        with self._lock:
            if self._env_override:
                self._active_token = self._env_override
                self._loaded_mtime_ns = None
                return self._active_token, False, "env:REMOTE_EXEC_TOKEN"

            ensure_runtime_directory(self.runtime_dir)
            with _CrossProcessLock(self._lock_file):
                if self.token_file.is_file():
                    token_value, mtime_ns = self._read_token_file()
                    self._active_token = token_value
                    self._loaded_mtime_ns = mtime_ns
                    return self._active_token, False, str(self.token_file)
                token_value = self._generate_token()
                self._write_token_file(token_value)
                self._active_token = token_value
                return token_value, True, str(self.token_file)

    def rotate(self) -> tuple[str, Path]:
        with self._lock:
            ensure_runtime_directory(self.runtime_dir)
            with _CrossProcessLock(self._lock_file):
                token_value = self._generate_token()
                self._write_token_file(token_value)
                self._active_token = token_value
                return token_value, self.token_file

    def _refresh_if_rotated_locked(self) -> None:
        if self._env_override or not self.token_file.is_file():
            return
        try:
            current_mtime_ns = self.token_file.stat().st_mtime_ns
        except OSError:
            return
        if self._loaded_mtime_ns is not None and current_mtime_ns == self._loaded_mtime_ns:
            return
        try:
            token_value, mtime_ns = self._read_token_file()
        except (OSError, ValueError):
            return
        self._active_token = token_value
        self._loaded_mtime_ns = mtime_ns

    def verify(self, candidate: str) -> bool:
        if not candidate:
            return False
        with self._lock:
            self._refresh_if_rotated_locked()
            expected = self._active_token
        if not expected:
            return False
        return hmac.compare_digest(expected, candidate)


def redact_environment_keys(environment_overrides: dict[str, Any] | None) -> list[str]:
    if not isinstance(environment_overrides, dict):
        return []
    return sorted(str(key) for key in environment_overrides.keys())


class InstanceRegistry:
    def __init__(
        self,
        project_runtime_dir: Path,
        *,
        global_registry_dir: Path | None = None,
        enable_global: bool = True,
    ) -> None:
        self.project_instances_dir = project_runtime_dir / "instances"
        self.project_instances_dir.mkdir(parents=True, exist_ok=True)
        self.global_instances_dir = (
            (global_registry_dir or resolve_global_registry_dir()) if enable_global else None
        )
        if self.global_instances_dir is not None:
            self.global_instances_dir.mkdir(parents=True, exist_ok=True)
        self._registered_files: list[Path] = []
        self._record: dict[str, Any] | None = None
        self._lock = threading.Lock()

    def register(self, record: dict[str, Any]) -> None:
        instance_id = sanitize_slug(str(record.get("instance_id") or f"pid-{os.getpid()}"))
        filename = f"{instance_id}.json"
        payload = json.dumps(record, indent=2, ensure_ascii=False).encode("utf-8")
        targets = [self.project_instances_dir / filename]
        if self.global_instances_dir is not None:
            global_name = f"{instance_id}-{os.getpid()}.json"
            targets.append(self.global_instances_dir / global_name)
        with self._lock:
            self._record = dict(record)
            self._registered_files = targets
            for path in targets:
                _write_bytes_atomic(path, payload)

    def update(self, **fields: Any) -> None:
        with self._lock:
            if self._record is None or not self._registered_files:
                return
            self._record.update(fields)
            payload = json.dumps(self._record, indent=2, ensure_ascii=False).encode("utf-8")
            for path in self._registered_files:
                _write_bytes_atomic(path, payload)

    def unregister(self) -> None:
        with self._lock:
            files = list(self._registered_files)
            self._registered_files = []
            self._record = None
        for path in files:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _scan_directory(self, directory: Path | None) -> list[dict[str, Any]]:
        if directory is None or not directory.is_dir():
            return []
        active: list[dict[str, Any]] = []
        for entry in sorted(directory.glob("*.json")):
            try:
                parsed = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(parsed, dict):
                continue
            pid = parsed.get("pid")
            if not isinstance(pid, int) or not is_process_alive(pid):
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            active.append(parsed)
        return active

    def list_active(self, *, scope: str = "all") -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        seen: set[tuple[int, str]] = set()
        dirs = [self.project_instances_dir]
        if scope == "all" and self.global_instances_dir is not None:
            dirs.append(self.global_instances_dir)
        for directory in dirs:
            for item in self._scan_directory(directory):
                dedup_key = (int(item.get("pid", 0)), str(item.get("instance_id", "")))
                if dedup_key not in seen:
                    seen.add(dedup_key)
                    records.append(item)
        records.sort(key=lambda row: (str(row.get("started_at_utc", "")), int(row.get("pid", 0))))
        return records


def _append_bytes_safe(path: Path, payload: bytes) -> None:
    for attempt in range(10):
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.01 * (attempt + 1))


class ProjectAuditLog:
    def __init__(self, runtime_dir: Path, *, instance_id: str | None = None) -> None:
        ensure_runtime_directory(runtime_dir)
        self.runtime_dir = runtime_dir
        self.instance_id = instance_id or f"pid-{os.getpid()}"
        self.audit_path = runtime_dir / "audit.jsonl"
        self.server_log_path = runtime_dir / "server.log"
        self._lock = threading.Lock()

    def write_server_line(self, message: str) -> None:
        line = f"[{utc_now_iso()}] [{self.instance_id} pid={os.getpid()}] {message}\n".encode("utf-8")
        with self._lock:
            _append_bytes_safe(self.server_log_path, line)

    def record_event(
        self,
        *,
        event_kind: str,
        transport: str,
        client_address: str,
        tool_name: str | None = None,
        summary: dict[str, Any] | None = None,
        ok: bool = True,
        exit_code: int | None = None,
        process_pid: int | None = None,
        duration_ms: float | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "timestamp_utc": utc_now_iso(),
            "instance_id": self.instance_id,
            "server_pid": os.getpid(),
            "event_kind": event_kind,
            "transport": transport,
            "client_address": client_address,
            "ok": ok,
        }
        if tool_name is not None:
            entry["tool_name"] = tool_name
        if summary is not None:
            entry["summary"] = summary
        if exit_code is not None:
            entry["exit_code"] = exit_code
        if process_pid is not None:
            entry["process_pid"] = process_pid
        if duration_ms is not None:
            entry["duration_ms"] = round(duration_ms, 2)
        if error_message is not None:
            entry["error_message"] = error_message

        encoded = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock:
            _append_bytes_safe(self.audit_path, encoded)
        return entry

    def read_recent(
        self,
        limit: int = 50,
        *,
        tool_filter: str | None = None,
        instance_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), 500))
        if not self.audit_path.is_file():
            return []
        with self._lock:
            raw_lines = self.audit_path.read_text(encoding="utf-8", errors="replace").splitlines()
        records: list[dict[str, Any]] = []
        for raw_line in raw_lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except ValueError:
                if not tool_filter and not instance_filter:
                    records.append({"raw_line": stripped, "parse_error": True})
                continue
            if not isinstance(parsed, dict):
                continue
            if tool_filter and parsed.get("tool_name") != tool_filter:
                continue
            if instance_filter and parsed.get("instance_id") != instance_filter:
                continue
            records.append(parsed)
        return records[-clamped:]
