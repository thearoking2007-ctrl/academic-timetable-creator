
@echo off
echo Installing dependencies...
pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo Failed to install dependencies. Please ensure Python and pip are installed.
    pause
    exit /b
)

echo Starting Server...
python server.py
pause
