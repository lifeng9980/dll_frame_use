@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONPATH=%CD%\src;%PYTHONPATH%"
if exist ".venv\Scripts\python.exe" set "PATH=%CD%\.venv\Scripts;%PATH%"
if not "%~1"=="" goto cli
python -X utf8 -m ir_test_runner --gui "examples\ws1000-fpa-production-v2"
if not errorlevel 1 exit /b 0
echo Runner failed to start. See the error above.
pause
exit /b 1

:cli
python -X utf8 -m ir_test_runner %*
exit /b %errorlevel%
