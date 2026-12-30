@echo off
setlocal

:: Configurable Tesla P40 daily runtime settings
set "POWER_W=150"
set "CORE_OFFSET=150"
set "TARGET_CORE=1911"

:: If copying this .bat file to your Desktop, set TOOLKIT_DIR to your repo folder
set "TOOLKIT_DIR=%~dp0"
if "%TOOLKIT_DIR:~-1%"=="\" set "TOOLKIT_DIR=%TOOLKIT_DIR:~0,-1%"

:: Self-elevate to Administrator if needed
fltmc >nul 2>&1
if not "%errorlevel%"=="0" (
    powershell.exe -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

echo Applying Tesla P40 daily profile: %POWER_W% W, +%CORE_OFFSET% MHz offset, target %TARGET_CORE% MHz...
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%TOOLKIT_DIR%\daily.ps1" -Action Apply -PowerW %POWER_W% -CoreOffset %CORE_OFFSET% -TargetCoreMhz %TARGET_CORE%
set "RC=%errorlevel%"
echo.
if "%RC%"=="0" (
    echo [OK] Tesla P40 daily profile applied.
) else (
    echo [ERROR] Failed with exit code %RC%.
)
pause
exit /b %RC%
