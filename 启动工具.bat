@echo off
setlocal
set "LAUNCHER=%~dp0launch.vbs"
if not exist "%LAUNCHER%" (
    echo The GUI launcher launch.vbs was not found.
    pause
    exit /b 1
)
wscript.exe "%LAUNCHER%" %*
if errorlevel 1 (
    echo The OSD tool could not be started.
    pause
    exit /b 1
)
endlocal
