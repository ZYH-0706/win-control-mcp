@echo off
chcp 65001 >nul
title wincontrol 控制台
cd /d "%~dp0"

set "PYW=C:\Users\HONOR\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe"
set "PY=C:\Users\HONOR\.workbuddy\binaries\python\versions\3.13.12\python.exe"

if exist "%PYW%" (
    start "" "%PYW%" -m wincontrol.webui
    goto :done
)
if exist "%PY%" (
    start "" "%PY%" -m wincontrol.webui
    goto :done
)
where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw -m wincontrol.webui
    goto :done
)
where python >nul 2>&1
if %errorlevel%==0 (
    start "" python -m wincontrol.webui
    goto :done
)
echo [错误] 找不到 Python，请先安装 Python 3.10+
pause
exit /b 1

:done
echo.
echo   已启动 wincontrol 控制台
echo   浏览器会自动打开控制面板。
echo   关闭控制窗口或结束 pythonw 进程即可停止服务。
echo.
timeout /t 3 >nul
exit /b 0
