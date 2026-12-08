@echo off
setlocal EnableExtensions
cd /d "%~dp0"

schtasks /Query /TN "自动排产服务" >nul 2>&1
if errorlevel 1 (
  echo 任务「自动排产服务」不存在，无需卸载。
) else (
  schtasks /Delete /TN "自动排产服务" /F
  echo 已删除计划任务「自动排产服务」。
  echo 注意：本次正在运行的服务进程不会自动停止，需要请双击 停止服务.bat。
)
echo.
pause
