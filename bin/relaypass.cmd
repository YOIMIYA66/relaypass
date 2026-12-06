@echo off
setlocal
set "NoDefaultCurrentDirectoryInExePath=1"
if defined RELAYPASS_PYTHON (
    "%RELAYPASS_PYTHON%" -P -X utf8 -c "import sys; sys.path.insert(0, sys.argv.pop(1)); from relaypass.cli import main; raise SystemExit(main())" "%~dp0.." %*
) else (
    python -P -X utf8 -c "import sys; sys.path.insert(0, sys.argv.pop(1)); from relaypass.cli import main; raise SystemExit(main())" "%~dp0.." %*
)
exit /b %ERRORLEVEL%
