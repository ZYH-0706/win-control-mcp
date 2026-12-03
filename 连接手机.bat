@echo off
chcp 65001 >nul
title 连接手机 - wincontrol
cd /d "%~dp0"
echo.
echo   这个向导会自己找你的手机，不用你抄 IP 和端口。
echo.
echo   先确认手机上做了这两件事：
echo     1. 设置 - 关于手机 - 连点「版本号」7 次（开发者选项已开可跳过）
echo     2. 开发者选项 - 打开「无线调试」（光开 USB 调试不够）
echo        小米/红米还要打开「USB 调试（安全设置）」
echo.
pause
python -m wincontrol.phone_setup %*
echo.
echo ------------------------------------------------------------
pause
