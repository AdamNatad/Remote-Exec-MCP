@echo off
setlocal EnableExtensions
title Remote Execution MCP: Tests
for %%I in ("%~dp0..") do set "MCP_DIR=%%~fI"

set "PYTHON_CMD="
for /f "delims=" %%P in ('where python 2^>nul') do if not defined PYTHON_CMD set "PYTHON_CMD=%%P"
if not defined PYTHON_CMD (
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 -I -B -m unittest discover -s "%MCP_DIR%" -p "test_*.py" -v
        set "RC=%ERRORLEVEL%"
        goto :done
    )
)
if not defined PYTHON_CMD for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if not defined PYTHON_CMD if exist "%%D\python.exe" set "PYTHON_CMD=%%D\python.exe"
if not defined PYTHON_CMD for /d %%D in ("C:\Python3*") do if not defined PYTHON_CMD if exist "%%D\python.exe" set "PYTHON_CMD=%%D\python.exe"
if not defined PYTHON_CMD (
    echo [failed] Python 3.11+ was not found on PATH ^(python / py^) or standard install folders.
    if not defined REMOTE_EXEC_NO_PAUSE pause
    exit /b 1
)

"%PYTHON_CMD%" -I -B -m unittest discover -s "%MCP_DIR%" -p "test_*.py" -v
set "RC=%ERRORLEVEL%"

:done
echo.
if "%RC%"=="0" (
    echo [ok] remote-exec-mcp tests passed.
) else (
    echo [failed] remote-exec-mcp tests failed ^(exit code %RC%^)
)
if not defined REMOTE_EXEC_NO_PAUSE pause
exit /b %RC%
