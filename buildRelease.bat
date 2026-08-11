@echo off
chcp 65001 >nul
echo ========================================
echo   C3B Compress 打包工具
echo ========================================
echo.

cd /d "%~dp0"

set "RELEASE_DIR=%~dp0release"
set "BUILD_TEMP=%~dp0build_temp"
set "APP_NAME=C3B-Compressor"

py -3 -m PyInstaller --version >nul 2>nul
if errorlevel 1 (
    echo [錯誤] 找不到 PyInstaller,請先安裝:
    echo         py -3 -m pip install pyinstaller
    echo.
    pause
    exit /b 1
)

echo 清理舊的輸出與暫存...
if exist "%RELEASE_DIR%" rmdir /s /q "%RELEASE_DIR%"
if exist "%BUILD_TEMP%" rmdir /s /q "%BUILD_TEMP%"

echo 開始打包...
echo.

py -3 -m PyInstaller ^
  --onefile ^
  --windowed ^
  --clean ^
  --noconfirm ^
  --name "%APP_NAME%" ^
  --distpath "%RELEASE_DIR%" ^
  --workpath "%BUILD_TEMP%" ^
  --specpath "%BUILD_TEMP%" ^
  c3b_gui.py

set "BUILD_RESULT=%ERRORLEVEL%"

echo 清理打包暫存檔...
if exist "%BUILD_TEMP%" rmdir /s /q "%BUILD_TEMP%"

echo.
if %BUILD_RESULT% EQU 0 (
    echo ========================================
    echo   打包完成！
    echo   主程式: %RELEASE_DIR%\%APP_NAME%.exe
    echo   單一執行檔,免安裝 Python 即可使用
    echo ========================================
) else (
    echo ========================================
    echo   打包失敗！請檢查錯誤訊息。
    echo ========================================
)

echo.
pause
