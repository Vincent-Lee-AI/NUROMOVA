@echo off
setlocal
cd /d "%~dp0"
set "APP_PY=python"
if exist "%USERPROFILE%\.conda\envs\DRL-HW03\python.exe" set "APP_PY=%USERPROFILE%\.conda\envs\DRL-HW03\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "APP_PY=%~dp0.venv\Scripts\python.exe"
"%APP_PY%" launch_web.py
if errorlevel 1 pause
endlocal
