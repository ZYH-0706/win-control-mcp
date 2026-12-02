@echo off
chcp 65001 >nul
echo Stopping wincontrol daemon...
powershell -Command "Get-CimInstance Win32_Process -Filter \"name='pythonw.exe'\" | Where-Object { $_.CommandLine -like '*wincontrol.daemon*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Output ('Stopped PID ' + $_.ProcessId) }"
echo.
echo Done.
pause
