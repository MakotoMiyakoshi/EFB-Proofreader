@echo off
setlocal
set "WS=%~1"
if "%WS%"=="" set "WS=test"
cd /d "%~dp0.."
".runtime\python\python.exe" -m efb_proofreader --workspace %WS% stop
timeout /t 3 >nul
