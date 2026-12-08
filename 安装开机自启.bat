@echo off
setlocal EnableExtensions
cd /d "%~dp0"

echo ============================================
echo 安装「自动排产服务」开机自启计划任务
echo ============================================
echo.
echo 请确认本窗口是「以管理员身份运行」，否则会失败。
echo.

schtasks /Query /TN "自动排产服务" >nul 2>&1
if not errorlevel 1 (
  echo 任务「自动排产服务」已存在，先删除旧任务...
  schtasks /Delete /TN "自动排产服务" /F >nul 2>&1
)

schtasks /Create /TN "自动排产服务" /TR "\"%~dp0启动服务.bat\"" /SC ONSTART /RU "SYSTEM" /RL HIGHEST /F
if errorlevel 1 (
  echo [失败] 计划任务创建失败，请右键本文件选「以管理员身份运行」。
) else (
  echo [成功] 计划任务已创建：开机自启，账户 SYSTEM。
  echo 现在手动启动一次：
  schtasks /Run /TN "自动排产服务"
  echo.
  echo 验证：浏览器打开 http://localhost:9100/api/health
)
echo.
pause
