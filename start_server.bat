@echo off
REM One Flower Scorer - local backend (http://127.0.0.1:8000/app)
REM Keep this window open while using the app.
cd /d "%~dp0"
"C:\Users\XIANG\.workbuddy\binaries\python\versions\3.13.12\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8000
echo.
echo Backend stopped. Press any key to close.
pause >nul
