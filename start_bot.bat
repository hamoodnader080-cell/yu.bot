@echo off
chcp 65001 > nul
echo ======================================================
echo    بوت مراقبة شواغر مواد جامعة اليرموك (YU Seat Bot)
echo ======================================================
echo.

if not exist .env (
    echo [!] ملف .env غير موجود. يتم إنشاء نسخة من .env.example...
    copy .env.example .env > nul
    echo [!] يرجى فتح ملف .env ووضع رمز توكن البوت BOT_TOKEN ثم إعادة التشغيل.
    notepad .env
    pause
    exit /b
)

echo [*] جاري تشغيل البوت المحدث...
if exist .venv\Scripts\python.exe (
    .venv\Scripts\python.exe bot.py
) else (
    python bot.py
)

pause
