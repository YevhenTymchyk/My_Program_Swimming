@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PY=python
where py >nul 2>nul && set PY=py
:run
%PY% -c "import serial, pyodbc" 2>nul || %PY% -m pip install -q --disable-pip-version-check --no-warn-script-location pyserial pyodbc
%PY% scoreboard.py %*
if %errorlevel%==3 goto run
pause
