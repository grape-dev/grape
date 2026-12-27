@echo off
cd /d "%~dp0" || exit /b 1
python quickstart.py --foreground %*
set "rc=%errorlevel%"
if not "%rc%"=="0" pause
exit /b %rc%
