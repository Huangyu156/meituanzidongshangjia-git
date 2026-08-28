@echo off
setlocal
rem ================================================================
rem  MeituanAutoLister - remove the daily scheduled task
rem  Deletes the task created by install_scheduled_task.bat.
rem ================================================================
set "TASK_NAME=MeituanAutoListerDailyRun"

schtasks /delete /tn "%TASK_NAME%" /f

if errorlevel 1 (
    echo [ERROR] Failed to delete task "%TASK_NAME%" (or it does not exist).
    pause
    exit /b 1
)

echo Scheduled task "%TASK_NAME%" deleted successfully.
pause
