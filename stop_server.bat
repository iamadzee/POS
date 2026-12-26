@echo off
setlocal

wsl.exe bash -lc "pkill -INT -f '[p]ython.*manage.py runserver'"

if errorlevel 1 (
  echo The Times Medical POS server was not running.
) else (
  echo Times Medical POS server stopped.
)
endlocal
