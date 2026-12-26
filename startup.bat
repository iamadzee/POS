@echo off
setlocal

set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "STARTUP_SCRIPT=%STARTUP_DIR%\TimesMedicalPOSServer.bat"

copy /Y "%~dp0start_server.bat" "%STARTUP_SCRIPT%" >nul
if errorlevel 1 (
  echo Could not register the startup server script.
  pause
  exit /b 1
)

call "%STARTUP_SCRIPT%"
echo Times Medical POS server registered to start at Windows login.
endlocal
