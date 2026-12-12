<p align="center">
  <img src="assets/remote-exec-mcp-social-preview-2560x1280.png" alt="Remote-Exec-MCP: Let AI Agents run commands on your machine. Parallel, Guarded, Zero Dependencies. Made with love by Adam Natad." width="100%" />
</p>

<h1 align="center">Remote-Exec-MCP<br /><sub>Remote Execution MCP Server for AI Agents</sub></h1>

<p align="center">
  Remote-Exec-MCP is a Free, Open-Source, Zero-Dependency MCP Server that lets AI Agents run Shell Commands in Parallel, manage Background Jobs, and launch Desktop Apps on your Windows, macOS, or Linux machine over Streamable HTTP, Stdio, or CLI, built entirely on the Python 3.11+ Standard Library.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22C55E.svg" alt="License: MIT" /></a>
  <a href="https://pypi.org/project/remote-exec-mcp/"><img src="https://img.shields.io/pypi/v/remote-exec-mcp.svg?label=pypi&amp;logo=pypi&amp;logoColor=white&amp;color=8B5CF6" alt="PyPI version" /></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB.svg?logo=python&amp;logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/dependencies-zero-F97316.svg" alt="Dependencies: zero" />
  <a href="https://github.com/AdamNatad/Remote-Exec-MCP/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/AdamNatad/Remote-Exec-MCP/tests.yml?branch=main&amp;label=tests&amp;logo=githubactions&amp;logoColor=white" alt="Tests on Windows, macOS and Linux" /></a>
  <br />
  <img src="https://img.shields.io/badge/MCP-Streamable%20HTTP%20%7C%20stdio%20%7C%20CLI-EC4899.svg?logo=modelcontextprotocol&amp;logoColor=white" alt="MCP: Streamable HTTP, stdio and CLI" />
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-0EA5E9.svg" alt="Platforms: Windows, macOS and Linux" />
  <img src="https://img.shields.io/badge/works%20with-Antigravity-14B8A6.svg" alt="Works with Antigravity" />
  <br />
  <a href="https://x.com/AdamNatad"><img src="https://img.shields.io/badge/%40AdamNatad-000000.svg?logo=x&amp;logoColor=white" alt="Adam Natad on X: @AdamNatad" /></a>
</p>

> [!TIP]
> **Best for Antigravity on Windows.** If Antigravity's runexec sandbox bug keeps your Agents from running commands on Windows, connect Antigravity to Remote-Exec-MCP and let them run commands through it instead.

<a id="connect-a-client"></a>

<p align="center">
  <a href="#connect-any-mcp-client"><img src="assets/remote-exec-mcp-connect-a-client-button.svg" alt="Connect a Client: One Prompt" height="40" /></a>
  <a href="https://pypi.org/project/remote-exec-mcp/"><img src="assets/remote-exec-mcp-pypi-button.svg" alt="PyPI: pip install remote-exec-mcp" height="40" /></a>
</p>

Paste this prompt into your AI Agent and it sets up Remote-Exec-MCP for you, installing it the best way for your machine: uv, pip, or a clone from GitHub. It runs over stdio, so there is no port to open and no token to copy.

```text
Set up the Remote-Exec-MCP MCP server for this project.

1. Pick the first way that works on this machine:
   a. uv is installed (uvx --version works): nothing to install.
   b. Python 3.11 or newer with pip:
        python -m pip install --user remote-exec-mcp
      If pip refuses because this Python is externally managed, use c.
   c. Clone https://github.com/AdamNatad/Remote-Exec-MCP.git next to
      this project. It needs only Python 3.11 or newer.
2. Add an MCP server named "remote-exec" to your MCP configuration, in the
   format your client expects, with full absolute paths:
     a. command: <full path to uvx>
        args: ["remote-exec-mcp", "--stdio",
               "--project-root", "<this project>"]
     b. command: <full path to that Python>
        args: ["-m", "remote_exec_mcp", "--stdio",
               "--project-root", "<this project>"]
     c. command: <full path to that Python>
        args: ["-I", "-B", "<Remote-Exec-MCP>/server.py", "--stdio",
               "--project-root", "<this project>"]
3. Ask me to reload MCP servers, then call the remote_host_status tool to
   confirm it works.

If you cannot run commands or edit your MCP configuration yourself, tell
me exactly what to run and paste, step by step, instead.
```

Sharing one server over HTTP, or setting it up by hand? See [Connect Any MCP Client](#connect-any-mcp-client).

## Contents

- **[Features](#features)**
- **[Why Remote-Exec-MCP?](#why-remote-exec-mcp)**
- **[Quick Start](#quick-start)**
- **[Connect Any MCP Client](#connect-any-mcp-client)**
- **[Multi-Instance and Multi-Project Workflows](#multi-instance-and-multi-project-workflows)**
- **[Tools Reference](#tools-reference)**
- **[CLI Flags and Environment Variables](#cli-flags-and-environment-variables)**
- **[Project and Storage Detection](#project-and-storage-detection)**
- **[Security Model and Guardrails](#security-model-and-guardrails)**
- **[Repository Layout and Tests](#repository-layout-and-tests)**

## Features

| Feature | Description |
| --- | --- |
| ⚡&nbsp;Parallel&nbsp;by&nbsp;Default | Multi-threaded HTTP and Stdio, bounded worker pools, and `run_commands_parallel` for up to 64 commands in one call, so one long build never blocks `ping` or any other tool call. |
| 🧩&nbsp;Zero&nbsp;Dependencies | Pure Python 3.11+ Standard Library: no `pip install`, no build step, and a fast startup. |
| 🔌&nbsp;Three&nbsp;Transports | Streamable HTTP (`/mcp`), multi-threaded Stdio, or a direct CLI call with `--call`. |
| 🖥️&nbsp;Multi-Instance | Run as many instances as you need: `--auto-port` picks free ports (`8787`, `8788`, `8789`) and lists every live instance across your projects. |
| 📦&nbsp;Drop-In&nbsp;Portable | Copy the folder into any repository, or run one shared copy with `--project-root`, on Windows, macOS, and Linux. |
| 🔐&nbsp;Secure&nbsp;by&nbsp;Default | Bearer and `X-API-Key` auth checked in constant time, tokens stored with Windows DPAPI or as `0600` files, strict browser `Origin` checks, live token rotation, and an append-only JSONL audit log. |
| 🌐&nbsp;LAN&nbsp;and&nbsp;HTTPS&nbsp;Tunnel | Share it on your LAN with `start-lan`, or reach it from anywhere through a co-managed cloudflared HTTPS tunnel with `start-tunnel`. |
| 🚀&nbsp;Apps&nbsp;and&nbsp;Processes | Launch desktop apps, files, and URLs detached, list running processes, and stop them by PID. |

## Why Remote-Exec-MCP?

Most MCP shell servers are single-threaded (one long `cargo build` or `npm test` freezes `ping` and every other tool call), pull in large Node/Python dependency trees, or collide when you work on two projects at once.

Remote-Exec-MCP keeps everything in 4 readable stdlib modules:

```text
  MCP Clients (Antigravity, Cursor, VS Code, Codex, Windsurf, curl, scripts)
        │
        ├── Streamable HTTP (POST /mcp, GET /health, DELETE /mcp)
        │     ├── Localhost (127.0.0.1)
        │     ├── LAN (0.0.0.0 + auto IPv4 discovery)
        │     └── Co-managed Cloudflare HTTPS Tunnel (--tunnel)
        ├── Multi-threaded Stdio (--stdio, non-blocking worker pool)
        └── Direct CLI (--call <tool>)
        │
        ▼
  server.py (JSON-RPC 2.0 Dispatcher · 12 Tools · Full Discovery)
        │
        ├── exec_engine.py    Bounded parallel slots · run_commands_parallel · jobs · app launcher
        ├── http_transport.py ThreadingHTTPServer · SO_EXCLUSIVEADDRUSE · chunked body · auto-port
        └── storage.py        DPAPI/0600 token store · live rotation · InstanceRegistry · audit.jsonl
```

## Quick Start

**Requirements:** Python `3.11+`, and nothing else: Remote-Exec-MCP has zero dependencies. Optional: [`cloudflared`](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) only if you use `--tunnel`.

### Install From PyPI

```bash
pip install remote-exec-mcp
remote-exec-mcp --show-token
```

With [uv](https://docs.astral.sh/uv/), skip the install:

```bash
uvx remote-exec-mcp --show-token
```

Run either one from your project folder, or pass `--project-root`. Installed from PyPI? Use `remote-exec-mcp` wherever this README says `python -I -B server.py`.

### Or Clone From GitHub

A clone also gives you the double-click launchers below.

```bash
git clone https://github.com/AdamNatad/Remote-Exec-MCP.git
cd Remote-Exec-MCP
```

### Option A: Windows (double-click or terminal)

```powershell
# 1. Start Streamable HTTP server (127.0.0.1:8787 with automatic multi-instance port fallback)
windows\start.bat

# 2. View & copy your DPAPI-encrypted Bearer token + ready-to-paste client JSON
windows\show-token.bat

# 3. (Optional) See all live instances across projects
windows\instances.bat
```

### Option B: macOS / Linux

```sh
# 1. Start Streamable HTTP server
sh posix/start.sh

# 2. View your Bearer token + ready-to-paste client JSON
sh posix/show-token.sh

# 3. (Optional) List all live instances across projects
sh posix/instances.sh
```

### Option C: Direct Python (any OS, any folder)

```bash
python -I -B server.py --mode http --auto-port
python -I -B server.py --show-token
```

Verify liveness without printing any secret:

```bash
curl http://127.0.0.1:8787/health
```

## Connect Any MCP Client

The quickest way is one prompt you paste into your AI Agent: <a href="#connect-a-client"><ins><strong>Copy Prompt</strong></ins></a>

To share one server between several agents over HTTP, or to set it up by hand, use the steps below.

### Manual Setup

#### Streamable HTTP

Run `show-token.bat` / `show-token.sh` to print this pre-filled with your live URL and token:

```json
{
  "mcpServers": {
    "remote-exec": {
      "type": "http",
      "url": "http://127.0.0.1:8787/mcp",
      "headers": {
        "Authorization": "Bearer <your-token>"
      }
    }
  }
}
```

- **Clients that strip `Authorization`:** pass `"X-API-Key": "<your-token>"` instead.
- **LAN access:** start with `start-lan.bat` / `start-lan.sh` (`--host 0.0.0.0 --auto-port`) and use the printed LAN IPv4 URL (allow inbound TCP on your Private firewall profile only).
- **Remote / cloud HTTPS access:** start with `start-tunnel.bat` / `start-tunnel.sh` (`--tunnel`) and paste the printed `https://<slug>.trycloudflare.com/mcp` URL. `Ctrl+C` shuts down both server and tunnel cleanly.

#### Local Concurrent Stdio (no network port)

```json
{
  "mcpServers": {
    "remote-exec": {
      "command": "/path/to/Remote-Exec-MCP/windows/stdio.cmd",
      "args": ["--project-root", "/path/to/your/project"]
    }
  }
}
```

On macOS/Linux, point `"command"` to `"/path/to/Remote-Exec-MCP/posix/stdio.sh"`. On any OS you can also point `"command"` at Python itself (`"python3"` on macOS/Linux) with `["-I", "-B", "/path/to/Remote-Exec-MCP/server.py", "--stdio", "--project-root", "/path/to/your/project"]`. Installed from PyPI, use `"command": "uvx"` with `["remote-exec-mcp", "--stdio", "--project-root", "/path/to/your/project"]`, or point `"command"` at the installed `remote-exec-mcp` with `["--stdio", "--project-root", "/path/to/your/project"]`.

#### Direct CLI (scripts, CI, quick checks)

```bash
python -I -B server.py --call remote_host_status
python -I -B server.py --call run_command --arguments '{"command":"git status -sb"}'
python -I -B server.py --call run_commands_parallel --arguments '{"commands":[{"label":"lint","command":"ruff check ."},{"label":"test","command":"pytest"}]}'
```

### Protocol Details

Remote-Exec-MCP speaks standard MCP JSON-RPC 2.0 (`2025-03-26` and compatible versions), accepts `Content-Length` and `Transfer-Encoding: chunked` (up to `8 MiB` default), responds in JSON or SSE (`Accept: text/event-stream`), supports trailing slashes (`/mcp/`), and handles standard discovery calls (`initialize`, `ping`, `tools/list`, `tools/call`, `resources/list`, `resources/templates/list`, `prompts/list`, `logging/setLevel`, `notifications/*`).

## Multi-Instance and Multi-Project Workflows

You can run **one shared copy** across all projects OR **drop this folder directly into each repo**:

```bash
# Run two separate projects side by side (auto-binds 8787 and 8788):
python -I -B server.py --auto-port --project-root ~/code/api --instance api
python -I -B server.py --auto-port --project-root ~/code/web --instance web

# Or double-click windows\start.bat twice in the same project for parallel workers:
# Instance 1 -> 127.0.0.1:8787
# Instance 2 -> 127.0.0.1:8788

# Give a specific worker its own isolated Bearer token:
python -I -B server.py --auto-port --instance worker-2 --token-scope instance

# See every live instance running across all projects on this machine:
python -I -B server.py --list-instances
```

### How multi-instance safety works
- **No silent Windows port collisions:** Windows sockets use `SO_EXCLUSIVEADDRUSE`, so `--auto-port` reliably detects occupied ports and binds the next free port (`port..port+100`). Pass `--strict-port` to fail fast instead of scanning.
- **Live instance registry:** running servers register lightweight JSON descriptors in `<logs>/instances/` and a per-user registry (`%LOCALAPPDATA%\remote-exec-mcp\instances\` on Windows, `~/.local/state/remote-exec-mcp/instances/` on POSIX), automatically pruning dead PIDs. Override with `--registry-dir` or disable with `--no-registry`.
- **Cross-process safe tokens & logs:** concurrent startups coordinate via an exclusive lockfile so they never race on token creation; `audit.jsonl` uses atomic OS appends tagged with `instance_id` and `server_pid`; rotating a token via `--rotate-token` automatically reloads in all live instances on the next request.

### Optional Per-Project Config (`.remote-exec-mcp.json`)

Place an optional `.remote-exec-mcp.json` at any project root to set project-specific defaults without repeating CLI flags (CLI flags always take precedence):

```json
{
  "host": "127.0.0.1",
  "port": 8787,
  "auto_port": true,
  "instance": "my-project",
  "logs_dir": "./logs/remote-exec-mcp",
  "token_scope": "project",
  "max_workers": 32,
  "max_concurrent_commands": 32,
  "max_request_bytes": 8388608,
  "allow_origins": []
}
```

## Tools Reference

Remote-Exec-MCP ships 12 tools.

| Tool | Purpose |
|---|---|
| `remote_host_status` | Returns `instance_id`, hostname, OS, username, project root, logs dir, available shells, active sync/background counts, concurrency limits, active instance count, and uptime. |
| `run_command` | Runs a shell (`auto`, `pwsh`, `powershell`, `cmd`, `bash`, `sh`, `zsh`) or direct `executable` + `arguments` without blocking other requests. Supports `stdin_text`, `encoding`, timeout tree-cleanup (up to 24h), and bounded stdout/stderr (up to 4 MiB). |
| `run_commands_parallel` | Runs up to **64 commands concurrently** in one call (`max_parallel`, `fail_fast`, optional shared `working_directory`) and returns ordered per-item results plus aggregate counts. |
| `start_background_command` | Launches a long-running async command streaming output to `jobs/<job_key>/stdout.log` + `stderr.log` (+ `meta.json`), returning `job_key` and `process_pid` immediately. |
| `get_background_command` | Polls status, exit code, PID, elapsed time, and trailing `stdout`/`stderr` (up to 1 MiB). Pass `wait_seconds` (`0` to `60`) to long-poll cleanly for completion without blocking other requests. |
| `list_background_commands` | Lists background commands tracked by this server instance (`include_finished`). |
| `stop_background_command` | Terminates a background job and (by default) its entire child process tree (`force`, `kill_tree`). |
| `launch_application` | Launches an app, executable, script, shortcut, folder, or URL detached so it outlives the server (`launch_mode`: `process` or `shell_open`; `window_style`: `normal`, `minimized`, `maximized`, `hidden`). |
| `list_running_processes` | Lists running processes with PID, name, window title, memory MB, and executable path (`name_filter`, `limit`; PowerShell `Get-Process` on Windows, `ps` on POSIX). |
| `stop_process_by_pid` | Terminates a process by PID (`force`, `kill_tree`), refusing system PIDs (`<= 4`) and the server's own PID. |
| `read_audit_log` | Reads recent `audit.jsonl` entries (`limit`, optional `tool_filter` and `instance_filter`). |
| `list_instances` | Lists live running Remote-Exec-MCP instances across all projects (`scope: "all"`) or just the current project (`scope: "project"`). |

### Example Tool Payloads

**Run multiple checks in parallel:**
```json
{
  "max_parallel": 4,
  "fail_fast": false,
  "commands": [
    { "label": "unit-tests", "command": "pytest -q" },
    { "label": "typecheck", "command": "mypy src" },
    { "label": "lint", "command": "ruff check ." }
  ]
}
```

**Pipe text to stdin (never written to audit logs):**
```json
{
  "executable": "python",
  "arguments": ["-c", "import sys; print(sys.stdin.read().upper())"],
  "stdin_text": "hello world\n"
}
```

**Wait cleanly on a background build without tight polling:**
```json
{
  "job_key": "job-20261212-080000-p1234-a1b2c3",
  "wait_seconds": 30,
  "tail_bytes": 32768
}
```

> **Note for direct callers:** alongside canonical schema fields (`working_directory`, `arguments`, `environment`, `timeout_seconds`, `stdin_text`), the execution engine also accepts common shorthand aliases (`cwd`, `args`, `env`, `timeout`, `stdin`).

## CLI Flags and Environment Variables

| CLI Flag | Env Variable | Default | Purpose |
|---|---|---|---|
| `--mode http\|stdio` / `--stdio` | None | `http` | Choose Streamable HTTP or concurrent stdio transport. |
| `--host <addr>` | None | `127.0.0.1` | HTTP bind host (`0.0.0.0` for LAN). |
| `--port <n\|auto>` | None | `8787` | HTTP port (`0` or `auto` lets the OS pick an ephemeral port). |
| `--auto-port` / `--strict-port` | None | off (`on` in launchers) | Scan next free port if busy, or force strict bind. |
| `--project-root <dir>` | `REMOTE_EXEC_PROJECT_ROOT` | auto-detected | Active project root and default command working directory. |
| `--logs-dir <dir>` | `REMOTE_EXEC_LOGS_DIR` | project-scoped | Runtime folder for token, `audit.jsonl`, `server.log`, `jobs/`. |
| `--instance <name>` | `REMOTE_EXEC_INSTANCE` | `<project>-<pid>-<hex>` | Friendly instance ID shown in logs, health, and registry. |
| `--token-scope project\|instance` | None | `project` | Share one token across a project's instances or isolate per instance. |
| `--max-workers <n>` | None | `32` | Worker threads for stdio, HTTP batches, and `run_commands_parallel`. |
| `--max-concurrent-commands <n>` | None | `= --max-workers` | Max simultaneous `run_command` subprocesses. |
| `--max-request-bytes <n>` | None | `8388608` (8 MiB) | Max HTTP JSON body size (`Content-Length` or chunked). |
| `--allow-origin <origin>` | None | none | Repeatable browser `Origin` allowlist (`*` allows all). |
| `--tunnel` | None | off | Start a co-managed `cloudflared` HTTPS quick tunnel (requires auth + loopback). |
| `--no-auth` | None | off | Disable HTTP Bearer auth (strictly refused on non-loopback or `--tunnel`). |
| `--registry-dir <dir>` / `--no-registry` | `REMOTE_EXEC_REGISTRY_DIR` | OS local state dir | Override or disable cross-project instance discovery. |
| `--show-token` / `--copy-token` / `--rotate-token` | `REMOTE_EXEC_TOKEN` | None | Inspect, copy, rotate, or override Bearer token in memory. |
| `--print-paths` / `--list-instances` | None | None | Print resolved paths or active instances as JSON (no secrets). |
| `--call <tool>` / `--arguments <json>` / `--arguments-file <path>` | None | None | Invoke any single tool directly from the CLI. |
| None | `REMOTE_EXEC_NO_PAUSE` | unset | Set to `1` to skip `pause` at the end of Windows `.bat` scripts. |

## Project and Storage Detection

**Project root resolution order:**
1. `--project-root` or `REMOTE_EXEC_PROJECT_ROOT`
2. `<project>/tools/build/remote-exec-mcp/server.py` → `<project>`
3. `<project>/(tools|scripts|mcp|dev)/remote-exec-mcp/server.py` → `<project>`
4. `<project>/remote-exec-mcp/server.py` (when parent contains `.git`, `.remote-exec-mcp.json`, `package.json`, `Cargo.toml`, `pyproject.toml`, `go.mod`, `Makefile`, `*.sln`, etc.) → `<project>`
5. Standalone placement → current working directory

The `remote-exec-mcp` folder name matches in any case, so a `Remote-Exec-MCP` clone is found too.

**Logs & token directory resolution order:**
1. `--logs-dir` or `REMOTE_EXEC_LOGS_DIR`
2. `logs_dir` inside `<project>/.remote-exec-mcp.json`
3. `<target-dir>/logs/remote-exec-mcp/` if `<project>/.cargo/config.toml` sets `[build] target-dir`
4. `<project>/logs/remote-exec-mcp/`

An automatic `.gitignore` containing `*` is created inside the runtime directory so tokens and execution logs are never accidentally committed.

## Security Model and Guardrails

> **Important:** Remote-Exec-MCP gives authenticated clients shell and process execution under your local OS user account. Treat your Bearer token with the same care as an SSH private key.

- **Auth required by default:** every `/mcp` call requires a 256-bit `rxmcp_...` token (`Authorization: Bearer <token>` or `X-API-Key`), verified with `hmac.compare_digest`.
- **Encrypted / restricted token storage:** stored with **Windows DPAPI** (`token.dpapi`, bound to your Windows user profile) on Windows, and `chmod 0600` (`token.secret`) on POSIX.
- **No accidental public exposure:** `--no-auth` is strictly rejected whenever binding non-loopback hosts (`0.0.0.0`) or enabling `--tunnel`.
- **DNS rebinding & cross-origin browser protection:** requests with an unrecognized `Origin` header are rejected (`403 Forbidden`) and logged unless explicitly permitted via `--allow-origin`.
- **Zero-secret audit trail:** `REMOTE_EXEC_TOKEN` is stripped from all child environments; `environment` values and `stdin_text` payloads are never written to `audit.jsonl` or `jobs/*/meta.json` (key names and byte counts only). The command line itself is logged (its first 400 characters), so pass secrets through `environment` or `stdin_text`, never inside the command text.
- **Safe unauthenticated `/health`:** returns liveness and instance ID only, never tokens, hostnames, or filesystem paths.
- **PID protection:** `stop_process_by_pid` refuses system PIDs (`<= 4`) and the MCP server's own PID.

## Repository Layout and Tests

```text
Remote-Exec-MCP/
├── remote_exec_mcp/          # The package published to PyPI
│   ├── server.py             # MCP JSON-RPC dispatcher (12 tools), concurrent stdio, CLI, tunnel manager
│   ├── http_transport.py     # High-concurrency Streamable HTTP, chunked bodies, SO_EXCLUSIVEADDRUSE, auto-port
│   ├── exec_engine.py        # Parallel command runner, background jobs, detached app launcher, process tools
│   ├── storage.py            # Portable root/log resolver, DPAPI/0600 token store, InstanceRegistry, audit log
│   ├── __init__.py           # Package version
│   └── __main__.py           # python -m remote_exec_mcp
├── server.py                 # Launcher for a cloned copy (the windows/ and posix/ scripts run it)
├── test_remote_exec_mcp.py   # Automated unit + live HTTP / stdio / multi-instance / portability test suite
├── windows/                  # Double-click Windows launchers (start, start-lan, start-tunnel, instances, show/rotate-token, test, stdio)
├── posix/                    # macOS / Linux shell wrappers (matching set)
├── assets/                   # Banner (1280x640 for GitHub, 2560x1280 for this README), Connect a Client and PyPI buttons, social/ post images
├── .github/workflows/        # Tests on Windows, macOS and Linux; publishing to PyPI on each release
├── pyproject.toml            # Package settings (zero dependencies)
├── .gitattributes
├── .gitignore
├── LICENSE
└── README.md
```

Run the full test suite (no external test runner needed):

```bash
python -I -B -m unittest discover -s . -p "test_*.py" -v
```

Or double-click `windows\test.bat` (Windows) / run `sh posix/test.sh` (macOS/Linux).

<p align="center">Made with ❤️ by <a href="https://papeliz.com/adam-natad/"><strong>Adam Natad</strong></a></p>
