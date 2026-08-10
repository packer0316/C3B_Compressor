@echo off
title C3B Compress
cd /d "%~dp0"

python --version >nul 2>nul
if errorlevel 1 goto nopython

where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "c3b_gui.py"
    exit /b 0
)
start "" /min python "c3b_gui.py"
exit /b 0

:nopython
echo.
echo  [錯誤] 找不到 Python,請先安裝 Python 3.7 以上版本,
echo         安裝時記得勾選 "Add python.exe to PATH"。
echo.
echo         https://www.python.org/downloads/
echo.
pause
exit /b 1
