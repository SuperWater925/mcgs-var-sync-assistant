@echo off
setlocal DisableDelayedExpansion
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0packaging\Install-Shortcuts.ps1" -DesktopShortcut %*
set "result=%ERRORLEVEL%"
if not "%result%"=="0" pause
exit /b %result%
