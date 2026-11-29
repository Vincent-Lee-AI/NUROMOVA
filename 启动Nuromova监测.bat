@echo off
title Nuromova N1 Realtime Monitor
setlocal EnableExtensions

set "PY=C:\Users\xree2\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not exist "%PY%" set "PY=python"
set "SCRIPT=%~dp0main.py"

echo.
echo  ==============================================
echo    Nuromova N1 - 8 Channel Realtime Monitor
echo  ==============================================
echo.
echo    [1] Live device   (default SN N1R26420015)
echo    [2] Demo mode     (synthetic signals, no hardware)
echo    [3] Exit
echo.
set "CHOICE="
set /p "CHOICE=Select 1/2/3 (Enter = 1): "

if "%CHOICE%"=="1" goto LIVE
if "%CHOICE%"=="2" goto DEMO
if "%CHOICE%"=="3" goto END
if "%CHOICE%"=="" goto LIVE
echo  Invalid input, starting live mode.
echo.

:LIVE
echo  Starting live mode...
"%PY%" "%SCRIPT%" --serial N1R26420015
goto DONE

:DEMO
echo  Starting demo mode...
"%PY%" "%SCRIPT%" --demo
goto DONE

:DONE
set "CODE=%ERRORLEVEL%"
echo.
echo  Exit code: %CODE%
if not "%CODE%"=="0" echo  Check runtime.log next to main.py if window closed unexpectedly.
if "%N1_NO_PAUSE%"=="1" goto END
echo.
pause

:END
endlocal
