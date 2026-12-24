@echo off
rem Starts EFB Proofreader with the test workspace. "start.cmd production" uses the production workspace.
setlocal
set "WS=%~1"
if "%WS%"=="" set "WS=test"
if not exist "%~dp0..\.runtime\python\pythonw.exe" (
  echo Please run setup first: right-click bin\setup.ps1, "Run with PowerShell".
  pause
  exit /b 1
)
start "" /D "%~dp0.." "%~dp0..\.runtime\python\pythonw.exe" -m efb_proofreader --workspace %WS% serve
