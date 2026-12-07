@echo off
rem Runs the profiler from this folder. Uses .venv if setup.bat has created it.
rem Usage: profiler.bat check ^| queries ^| profile  [-s system] [-o Object]
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m profiler %*
    exit /b
)

echo NOTE: .venv not found - using the system Python. Run setup.bat to create it.
where py >nul 2>nul
if errorlevel 1 goto usepython
py -3 -m profiler %*
exit /b
:usepython
python -m profiler %*
exit /b
