@echo off
setlocal
cd /d "%~dp0"

set "PYTHON_EXE=pythonw"
where pythonw >nul 2>&1
if errorlevel 1 (
    set "PYTHON_EXE=python"
    where python >nul 2>&1
    if errorlevel 1 (
        if exist "C:\Python314\pythonw.exe" set "PYTHON_EXE=C:\Python314\pythonw.exe"
    )
)

start "" "%PYTHON_EXE%" "%~dp0app.py" %*
