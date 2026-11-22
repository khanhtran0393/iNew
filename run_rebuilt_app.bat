@echo off
chcp 65001 >nul
title Khởi Chạy Bản Tái Tạo - iNew
echo ======================================================================
echo    KHỞI CHẠY ỨNG DỤNG MỚI TÁI TẠO (REBUILT EXECUTABLE)
echo ======================================================================
echo.
cd /d "%~dp0"

if exist "dist\iNew\iNew.exe" (
    echo [*] Đang khởi chạy tệp thực thi độc lập: dist\iNew\iNew.exe
    start "" "dist\iNew\iNew.exe"
) else if exist "iNew_Rebuilt.exe" (
    echo [*] Đang khởi chạy tệp thực thi: iNew_Rebuilt.exe
    start "" "iNew_Rebuilt.exe"
) else (
    echo [-] LỖI: Không tìm thấy tệp thực thi tái tạo!
    pause
    exit /b 1
)
