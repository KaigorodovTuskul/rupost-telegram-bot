@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"
if errorlevel 1 exit /b 1

where uv >nul 2>&1
if errorlevel 1 (
    echo ERROR: uv was not found. Install uv and restart this window.
    pause
    exit /b 1
)

set "RUPOST_ENV_FILE=%~dp0.env"
if not "%~1"=="" set "RUPOST_ENV_FILE=%~1"

if not exist "%RUPOST_ENV_FILE%" (
    echo ERROR: Configuration file was not found.
    echo Place .env next to this script or pass its path as the first argument.
    pause
    exit /b 2
)

rem uv 0.10 parses env-file paths with backslash escapes, including escaped spaces.
set "RUPOST_UV_ENV_FILE=%RUPOST_ENV_FILE:\=/%"
set "RUPOST_UV_ENV_FILE=%RUPOST_UV_ENV_FILE: =\ %"
uv run --locked --env-file "%RUPOST_UV_ENV_FILE%" rupost-bot
set "RUPOST_EXIT_CODE=%errorlevel%"
if not "%RUPOST_EXIT_CODE%"=="0" (
    echo Bot stopped with exit code %RUPOST_EXIT_CODE%.
    pause
)
exit /b %RUPOST_EXIT_CODE%
