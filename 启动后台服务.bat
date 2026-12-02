@echo off
chcp 65001 >nul
echo ============================================
echo  wincontrol daemon - background service
echo ============================================
echo.
echo Starting headless daemon (no console window)...
echo Panel will open at http://127.0.0.1:8766/panel
echo.

set PYW=C:\Users\HONOR\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe
if not exist "%PYW%" set PYW=pythonw

start "" "%PYW%" -m wincontrol.daemon

timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:8766/panel"

echo.
echo Daemon started in background.
echo Emergency stop hotkey: Ctrl+Alt+Shift+Backspace
echo Close the panel: just close the browser tab.
echo Stop the daemon: Task Manager - pythonw.exe, or run stop_daemon.bat
echo.
pause
