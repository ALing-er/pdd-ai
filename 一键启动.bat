@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 拼多多智能客服 Copilot 一键启动
if not exist "%~dp0scripts\start_all.ps1" (
  echo [错误] 未找到 scripts\start_all.ps1，请确认项目文件完整。
  pause
  exit /b 1
)
echo 正在启动...（首次运行会自动创建 .venv 并安装 requirements.txt 依赖）
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_all.ps1" %*
echo.
pause
