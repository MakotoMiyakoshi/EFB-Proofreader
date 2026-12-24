@echo off
rem First-time setup. Creates a private Python inside this folder only.
powershell -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0setup.ps1" %*
pause
