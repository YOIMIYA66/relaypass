@echo off
setlocal
set "RELAYPASS_HOME=%~dp0.."
set "PYTHONPATH=%RELAYPASS_HOME%;%PYTHONPATH%"
if defined RELAYPASS_PYTHON (
    "%RELAYPASS_PYTHON%" -X utf8 -c "import sys; sys.path.insert(0, sys.argv.pop(1)); from relaypass.cli import main; raise SystemExit(main())" "%~dp0.." %*
) else (
    python -X utf8 -c "import sys; sys.path.insert(0, sys.argv.pop(1)); from relaypass.cli import main; raise SystemExit(main())" "%~dp0.." %*
)
exit /b %ERRORLEVEL%
