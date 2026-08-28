@echo off
setlocal
rem ================================================================
rem  MeituanAutoLister v1.3.0 - scheduled batch entry (called by Windows
rem  Task Scheduler, or double-click to run manually).
rem  Runs the multi-account batch task and appends output to run.log
rem  in this same folder.
rem ================================================================
cd /d "%~dp0"

set "RUN_LOG=%~dp0run.log"

rem Use the project virtualenv when present, otherwise py -3.
set "PYTHON_CMD="
if exist "%~dp0venv\Scripts\python.exe" set "PYTHON_CMD=%~dp0venv\Scripts\python.exe"
if not defined PYTHON_CMD if exist "%~dp0.venv\Scripts\python.exe" set "PYTHON_CMD=%~dp0.venv\Scripts\python.exe"
if not defined PYTHON_CMD set "PYTHON_CMD=py -3"

rem Keep Python log output as UTF-8 so run.log is readable.
set "PYTHONIOENCODING=utf-8"

echo [%date% %time%] ==================== run_batch STARTS ==================== >> "%RUN_LOG%"
%PYTHON_CMD% -m meituan_lister.batch --execute >> "%RUN_LOG%" 2>&1
set "EXIT_CODE=%ERRORLEVEL%"
echo [%date% %time%] ==================== run_batch EXITS, code=%EXIT_CODE% ==================== >> "%RUN_LOG%"
exit /b %EXIT_CODE%
