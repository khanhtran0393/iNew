@echo off
chcp 65001 >nul
title Khởi Chạy Dự Phòng - REA Runtime Launcher
echo ======================================================================
echo    KHỞI CHẠY ỨNG DỤNG TÁI CẤU TRÚC (REA FALLBACK SCRIPT)
echo ======================================================================
echo.

cd /d "%~dp0"

set "PYTHONDONTWRITEBYTECODE=1"

if exist ".\.env.example" (
    if not exist ".\.env" (
        copy ".\.env.example" ".\.env" >nul
    )
)

set "PYTHON_EXE=python"
if exist ".venv\Scripts\python.exe" (
    set "PYTHON_EXE=.venv\Scripts\python.exe"
) else if exist "venv\Scripts\python.exe" (
    set "PYTHON_EXE=venv\Scripts\python.exe"
) else if exist "..\.venv\Scripts\python.exe" (
    set "PYTHON_EXE=..\.venv\Scripts\python.exe"
) else if exist "..\venv\Scripts\python.exe" (
    set "PYTHON_EXE=..\venv\Scripts\python.exe"
)

start "Backend Service [Port 8000]" /b "%PYTHON_EXE%" -B "main.py" --port 8000

timeout /t 2 /nobreak >nul

echo [*] Đang mở ứng dụng chính...
"%PYTHON_EXE%" -B "main.py"

echo.
echo [*] Đang dọn dẹp tiến trình backend trên cổng 8000...
for /f "tokens=5" %%a in ('netstat -aon ^| findstr :8000') do (
    taskkill /f /pid %%a >nul 2>&1
)
