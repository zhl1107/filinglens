@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto novenv

echo ================================================================
echo   FilingLens  -  starting
echo ----------------------------------------------------------------
echo   dir  : %CD%
echo   args : %*
echo ================================================================
echo.

".venv\Scripts\python.exe" app.py %*
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
    echo.
    echo ----------------------------------------------------------------
    echo   [EXIT] code %RC%
    echo   The message above says why. Common cases:
    echo     port busy  -^>  run.bat --port 5174
    echo     port busy  -^>  taskkill /PID ^<pid^> /F
    echo ----------------------------------------------------------------
    pause
)
exit /b %RC%

:novenv
echo [ERROR] .venv not found under %CD%
echo.
echo   python -m venv .venv
echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
echo.
pause
exit /b 1
