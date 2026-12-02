@echo off
setlocal
set "RELAY_HOME=%~dp0.."
set "PYTHONPATH=%RELAY_HOME%;%PYTHONPATH%"
if defined AGENT_RELAY_PYTHON (
    "%AGENT_RELAY_PYTHON%" -X utf8 -m agent_relay.cli %*
) else (
    python -X utf8 -m agent_relay.cli %*
)
exit /b %ERRORLEVEL%
