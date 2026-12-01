@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 拼多多智能客服 Copilot 一键启动
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_all.ps1" %*
echo.
pause
