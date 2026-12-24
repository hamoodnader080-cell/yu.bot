@echo off
setlocal
chcp 65001 > nul
cd /d "%~dp0"

rem Temporary demo settings; the saved .env and live database stay unchanged.
set "DEMO_MODE=True"
set "REQUIRE_ACTIVATION=False"

echo ======================================================
echo   Telegram bot demo - simulated university data
echo   Configure BOT_TOKEN in .env before starting.
echo   Press Ctrl+C to stop.
echo ======================================================

if not exist .env (
    echo Missing .env. Copy .env.example and configure BOT_TOKEN first.
    pause
    exit /b 1
)

if exist .venv\Scripts\python.exe (
    .venv\Scripts\python.exe -B bot.py
) else (
    python -B bot.py
)

pause
endlocal
