@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem === 解释器和端口解析：优先脚本同目录 runtime\python.exe，其次 PATH 的 python ===
set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" set "PY=python"
set "PORT=9100"
for /f "delims=" %%P in ('"%PY%" -c "import json;print(json.load(open('config/server.json',encoding='utf-8')).get('API_PORT','9100'))" 2^>nul') do set "PORT=%%P"

netstat -ano | findstr ":%PORT% " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
  echo 服务已经在运行：http://localhost:%PORT%/
  echo 需要停止请双击 停止服务.bat
  timeout /t 5 >nul
  exit /b 0
)

echo 正在启动自动排产服务...
start "自动排产服务（关闭此窗口即停止服务）" /MIN /D "%~dp0" "%PY%" run.py

timeout /t 5 >nul
curl -s -o nul -w "Health HTTP: %%{http_code}" http://127.0.0.1:%PORT%/api/health
echo.
echo 页面：http://localhost:%PORT%/
echo 接口：http://localhost:%PORT%/docs
echo 停止服务请双击 停止服务.bat
echo.
timeout /t 5 >nul
