@echo off
setlocal EnableExtensions
for %%I in ("%~dp0..") do set "MCP_DIR=%%~fI"

set "PYTHON_CMD="
for /f "delims=" %%P in ('where python 2^>nul') do if not defined PYTHON_CMD set "PYTHON_CMD=%%P"
if not defined PYTHON_CMD (
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 -I -B "%MCP_DIR%\server.py" --stdio %*
        exit /b %ERRORLEVEL%
    )
)
if not defined PYTHON_CMD for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PYTHON_CMD if exist "%%D\python.exe" set "PYTHON_CMD=%%D\python.exe"
if not defined PYTHON_CMD for /d %%D in ("C:\Python3*") do if not defined PYTHON_CMD if exist "%%D\python.exe" set "PYTHON_CMD=%%D\python.exe"
if not defined PYTHON_CMD (
    echo remote-exec: Python 3.11+ was not found on PATH ^(python / py^) or standard install folders 1>&2
    exit /b 1
)

"%PYTHON_CMD%" -I -B "%MCP_DIR%\server.py" --stdio %*
exit /b %ERRORLEVEL%
