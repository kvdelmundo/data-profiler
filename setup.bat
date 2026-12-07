@echo off
rem Creates .venv in this folder and installs the requirements into it.
rem Online:  pip downloads from PyPI.   Offline: put wheel files in .\wheels and they are used instead.
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    echo .venv already exists - reusing it.
    goto install
)

echo Creating virtual environment in .venv ...
where py >nul 2>nul
if errorlevel 1 goto usepython
py -3 -m venv .venv
goto checkvenv
:usepython
python -m venv .venv
:checkvenv
if not exist ".venv\Scripts\python.exe" (
    echo ERROR: could not create .venv. Check that Python 3.10+ is installed and on PATH.
    exit /b 1
)

:install
if exist "wheels\" (
    echo Installing from local wheels folder ^(offline^) ...
    ".venv\Scripts\python.exe" -m pip install --no-index --find-links wheels -r requirements.txt
) else (
    echo Installing from PyPI ...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
)
if errorlevel 1 (
    echo ERROR: package install failed. See the README section on offline installs.
    exit /b 1
)

echo Running self-test on synthetic data ...
".venv\Scripts\python.exe" -m pytest tests -q
if errorlevel 1 (
    echo WARNING: tests failed. The environment is installed, but check the output above.
    exit /b 1
)
echo.
echo Setup complete. Use profiler.bat check ^| queries ^| profile
exit /b 0
