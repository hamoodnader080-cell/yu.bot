@echo off
setlocal
chcp 65001 > nul
cd /d "%~dp0"

rem Use real SIS checks with separate local trial storage.
set "DEMO_MODE=False"
set "REQUIRE_ACTIVATION=False"
set "DATABASE_URL="
set "DATABASE_PATH=%~dp0yu_tracker.trial.db"

echo ======================================================
echo   Local live trial - real SIS checks, separate database
echo   BOT_TOKEN and LOG_CHANNEL_ID are loaded from .env.
echo   Telegram must be reachable before the bot can respond.
echo   Subscriptions are disabled for this local trial only.
echo   Press Ctrl+C to stop.
echo ======================================================

if exist .venv\Scripts\python.exe (
    .venv\Scripts\python.exe -B -u bot.py
) else (
    python -B -u bot.py
)

pause
endlocal
