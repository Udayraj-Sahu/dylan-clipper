@echo off
rem Starts the Telegram bot and restarts it if it ever crashes. Close this window to stop it.
cd /d "%~dp0"
set TMP=%~dp0.tmp
set TEMP=%~dp0.tmp
:loop
.venv\Scripts\python -u bot.py
echo Bot stopped - restarting in 10 seconds (close this window to quit)...
timeout /t 10 >nul
goto loop
