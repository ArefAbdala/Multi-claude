@echo off
title Multi-Claude Terminal
echo ============================================
echo   Multi-Claude Terminal
echo ============================================
echo.

:: Check Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python is not installed or not in PATH.
    pause
    exit /b 1
)

:: Check claude CLI
where claude >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Claude CLI not found. Install Claude Code first.
    pause
    exit /b 1
)

:: Pull latest from GitHub
echo Pulling latest from GitHub...
git -C "%~dp0" pull
echo.

:: Install dependencies if missing
echo Checking dependencies...
python -c "import fastapi" >nul 2>&1 || pip install fastapi
python -c "import uvicorn" >nul 2>&1 || pip install uvicorn
python -c "import winpty" >nul 2>&1 || pip install pywinpty

echo Starting Multi-Claude Terminal...
echo.
python "%~dp0multi_claude.py"
if errorlevel 1 (
    echo.
    echo [ERROR] Application exited with an error.
    pause
)
