@echo off
chcp 65001 >nul
cd /d "%~dp0"
python launcher.py %*
if errorlevel 9009 echo [ERROR] Python not found: install Python 3.9+ and add it to PATH.
pause
