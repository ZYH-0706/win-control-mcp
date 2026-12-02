@echo off
chcp 65001 >nul
echo ============================================
echo  Push wincontrol to GitHub
echo ============================================
echo.
echo Make sure you created an EMPTY public repo named:
echo   https://github.com/ZYH-0706/win-control-mcp
echo.
pause
git remote remove origin 2>nul
git remote add origin https://github.com/ZYH-0706/win-control-mcp.git
git branch -M main
git push -u origin main
echo.
echo DONE. Press any key to exit.
pause >nul
