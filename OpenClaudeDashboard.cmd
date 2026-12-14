REM SPDX-License-Identifier: MIT
@echo off
rem OpenClaude is now RouteYard. Runs RouteYardDashboard.ps1 even when the PowerShell execution policy blocks unsigned scripts.
rem Dashboard entry point for this checkout.
setlocal
set "CLAUDE_CHEAT_PS=powershell.exe"
where pwsh.exe >nul 2>nul && set "CLAUDE_CHEAT_PS=pwsh.exe"
"%CLAUDE_CHEAT_PS%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0RouteYardDashboard.ps1" %*
exit /b %ERRORLEVEL%
