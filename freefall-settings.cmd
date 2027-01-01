@echo off
setlocal
set "ROOT=%~dp0"
set "PYW=%ROOT%.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=%ROOT%.venv\Scripts\python.exe"
start "" "%PYW%" "%ROOT%scripts\settings_app.py" %*
