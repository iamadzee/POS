@echo off
setlocal

wsl.exe bash -lc "pkill -INT -f '[p]ython.*manage.py runserver'"

if errorlevel 1 (
  echo The Time Medical POS server was not running.
) else (
  echo Time Medical POS server stopped.
)
endlocal
