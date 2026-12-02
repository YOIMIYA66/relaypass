@echo off
setlocal
set "RELAYPASS_HOME=%~dp0.."
set "PYTHONPATH=%RELAYPASS_HOME%;%PYTHONPATH%"
if defined RELAYPASS_PYTHON (
    "%RELAYPASS_PYTHON%" -X utf8 -m relaypass.cli %*
) else (
    python -X utf8 -m relaypass.cli %*
)
exit /b %ERRORLEVEL%
