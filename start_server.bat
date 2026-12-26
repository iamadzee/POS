@echo off
setlocal

start "Time Medical POS Server" wsl.exe bash -lic "cd /home/azlaan2154/times_medical && python manage.py runserver 0.0.0.0:8000 --noreload"

echo Time Medical POS server started.
echo Open http://localhost:8000
endlocal
