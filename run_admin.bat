@echo off
cd /d "%~dp0"
set "APP_DIR=%~dp0"
set "PYEXE=pythonw.exe"
if exist ".venv\Scripts\pythonw.exe" (
    set "PYEXE=%~dp0.venv\Scripts\pythonw.exe"
)
powershell -NoProfile -Command "$dir = $env:APP_DIR.TrimEnd('\'); $argsList = @('main.py') + @($args); Start-Process -FilePath $env:PYEXE -ArgumentList $argsList -WorkingDirectory $dir -Verb RunAs" %*
