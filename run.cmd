@echo off
setlocal
chcp 65001 >nul

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0douyin_ai_break.py" %*
    exit /b %errorlevel%
)

where python >nul 2>nul
if %errorlevel%==0 (
    python "%~dp0douyin_ai_break.py" %*
    exit /b %errorlevel%
)

echo Python 3.10+ was not found. Install Python or run with the full path to python.exe.
exit /b 2
