@echo off
setlocal
chcp 65001 >nul
pwsh.exe -NoLogo -NoProfile -NonInteractive -File "%~dp0scrmux-audio.ps1" -Serial "%~1" -Port "%~2"
exit /b %errorlevel%
