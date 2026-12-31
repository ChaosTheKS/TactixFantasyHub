@echo off
REM One-click local start for Fantasy Hub (Windows). Needs Python 3.10+ from python.org (tick "Add to PATH").
cd /d "%~dp0"
where py >nul 2>nul && (set PY=py -3) || (set PY=python)
if not exist .venv (
  %PY% -m venv .venv || goto :fail
)
call .venv\Scripts\activate.bat
python -m pip install -q -r requirements.txt || goto :fail
REM gunicorn is Linux-only; harmless to skip here
echo.
echo Fantasy Hub starting at http://127.0.0.1:5000  (Ctrl+C to stop)
echo First-run admin passwords are in instance\initial_credentials.txt
start "" http://127.0.0.1:5000
python run.py
goto :eof
:fail
echo Setup failed. Check that Python 3.10+ is installed and on PATH.
pause
