@echo off
setlocal
title workbuddy2api - Restart
cd /d "%~dp0"

echo ========================================
echo   workbuddy2api Restart Service
echo ========================================
echo.
echo Stop - wait for the old instance to fully exit - start - wait for ready.
echo Requests arriving during the drain get 503 by design; this script waits
echo instead of stacking more stop signals.
echo.

set "PORTARG="
if not "%~1"=="" set "PORTARG=-Port %~1"
if "%PORTARG%"=="" if not "%WB_PORT%"=="" set "PORTARG=-Port %WB_PORT%"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\restart.ps1" %PORTARG%
set "RC=%ERRORLEVEL%"

if "%RC%"=="0" (
    echo Restart OK.
) else if "%RC%"=="4" (
    echo Restart did not reach ready. Old instance may still be draining.
    echo   See logs\restart-run.log and logs\admin.log
) else (
    echo Restart failed with code %RC%.
)
echo.
pause
exit /b %RC%
