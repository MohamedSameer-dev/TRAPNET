@echo off
title TRAPNET Edge AI Live System
cd /d "%~dp0"
echo ========================================================
echo   TRAPNET - CCTV + YOLO26 + SSIM + ESP32 Live System
echo ========================================================
echo.
echo   Make sure Arduino IDE Serial Monitor is CLOSED so Python
echo   can connect to ESP32 on COM9!
echo.
".venv\Scripts\python.exe" app.py
pause
