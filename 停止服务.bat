@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" set "PY=python"
set "PORT=9100"
for /f "delims=" %%P in ('"%PY%" -c "import json;print(json.load(open('config/server.json',encoding='utf-8')).get('API_PORT','9100'))" 2^>nul') do set "PORT=%%P"

echo 正在关闭自动排产服务（端口 %PORT%）...
set "FOUND=0"
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":%PORT% " ^| findstr "LISTENING"') do (
  echo 结束进程 PID %%a
  taskkill /F /PID %%a >nul 2>&1
  set "FOUND=1"
)
if "!FOUND!"=="1" (
  echo 服务已关闭
) else (
  echo 未发现正在运行的服务（端口 %PORT% 无监听）
)
echo.
timeout /t 3 >nul
