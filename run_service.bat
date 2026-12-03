@echo off
rem 常驻服务模式：同端口提供接口索引(/, JSON) + REST(/api/*) + MCP(/mcp) + 旧式 SSE(/sse)
rem 关闭本窗口 = 停止服务；开机自启用 autostart_on.bat
chcp 65001 >nul
cd /d "%~dp0"
echo   API    : http://127.0.0.1:8790/     (JSON endpoint index; no web UI by design)
echo   MCP    : http://127.0.0.1:8790/mcp   (AI 客户端注册: register_mcp.py --url)
echo   (微信需保持登录；服务会自动重连)
".venv\Scripts\python.exe" -B "wechat_reader_mcp\service.py"
pause
