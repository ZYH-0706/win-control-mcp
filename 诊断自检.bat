@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo  wincontrol - 环境自检
echo ============================================
echo.
set PY=python
if exist "C:\Users\HONOR\.workbuddy\binaries\python\versions\3.13.12\python.exe" set PY="C:\Users\HONOR\.workbuddy\binaries\python\versions\3.13.12\python.exe"
%PY% -m wincontrol.doctor
echo.
pause
