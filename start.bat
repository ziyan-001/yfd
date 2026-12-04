@echo off
REM 知识库一键启动：同时拉起 Web 前端（:8000）与本地 capture 采集服务（:8766/mcp）
cd /d "%~dp0"

echo [1/2] 启动 capture 采集服务（:8766）...
start "capture-mcp" cmd /k "cd /d %~dp0 && python capture\server.py --http"

timeout /t 2 /nobreak >nul

echo [2/2] 启动知识库 Web 前端（:8000）...
start "knowledge-web" cmd /k "cd /d %~dp0 && python -m uvicorn web.app:app --host 127.0.0.1 --port 8000"

echo.
echo 已启动：
echo   Web 前端   http://127.0.0.1:8000
echo   Capture    http://127.0.0.1:8766/mcp
echo.
pause
