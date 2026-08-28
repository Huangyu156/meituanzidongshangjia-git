@echo off
setlocal
rem ================================================================
rem  MeituanAutoLister - install the daily scheduled task
rem  Creates a Task Scheduler task that runs run_batch.bat every day
rem  at 02:30, as the CURRENT interactive Windows user.
rem
rem  IMPORTANT - do NOT run this file as Administrator.
rem  IMPORTANT - NO /RU SYSTEM:
rem    Chrome profiles live under %LOCALAPPDATA% of the user who
rem    owns them; the task MUST run as that same user or it cannot
rem    open the profile and the saved login state is lost.
rem    Omitting /RU keeps the task bound to the current user.
rem ================================================================
cd /d "%~dp0"

set "TASK_NAME=MeituanAutoListerDailyRun"
set "TASK_COMMAND=%~dp0run_batch.bat"
set "TASK_TIME=02:30"

rem /SC DAILY /ST 02:30 -> once per day at 02:30, as current user.
schtasks /create /tn "%TASK_NAME%" /tr "\"%TASK_COMMAND%\"" /sc DAILY /st %TASK_TIME% /f

if errorlevel 1 (
    echo [ERROR] Failed to create scheduled task "%TASK_NAME%".
    echo         Run this file as the normal user (NOT as Administrator),
    echo         then try again.
    pause
    exit /b 1
)

echo.
echo Scheduled task "%TASK_NAME%" created successfully.
echo   Command : %TASK_COMMAND%
echo   Schedule: every day at %TASK_TIME%
echo   User    : current user (no SYSTEM)
echo.
echo Useful commands:
echo   change time : schtasks /change /tn "%TASK_NAME%" /st 06:00
echo   run now     : schtasks /run /tn "%TASK_NAME%"
echo   remove task : double-click uninstall_scheduled_task.bat
pause
