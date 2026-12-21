@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo  Sporttery Prediction - Web Console
echo  Browser will open. Press Ctrl+C or close this window to stop.
echo ============================================================
python web.py --open %*
if errorlevel 9009 echo [ERROR] Python not found: install Python 3.9+ and add it to PATH.
pause
