@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
rem Dependencies live in the shared venv. Set EMAIL_AGENT_PYTHON to use another interpreter.
if "%EMAIL_AGENT_PYTHON%"=="" set "EMAIL_AGENT_PYTHON=E:\netease-ai-companion\venv\Scripts\python.exe"
if not exist "%EMAIL_AGENT_PYTHON%" (
    echo [run.bat] Python interpreter not found: %EMAIL_AGENT_PYTHON%
    echo [run.bat] Set EMAIL_AGENT_PYTHON to a venv where requirements.txt is installed.
    exit /b 1
)
"%EMAIL_AGENT_PYTHON%" main.py %*
