@echo off
rem 开机自启：在 shell:startup 建快捷方式，用 pythonw 静默后台运行服务（日志: <data_dir>\service.log）
chcp 65001 >nul
cd /d "%~dp0"
set "ROOT=%~dp0"
powershell -NoProfile -Command "$lnk=[Environment]::GetFolderPath('Startup')+'\wechat-reader-service.lnk'; $ws=New-Object -ComObject WScript.Shell; $s=$ws.CreateShortcut($lnk); $s.TargetPath='%ROOT%.venv\Scripts\pythonw.exe'; $s.Arguments='-B wechat_reader_mcp\service.py --quiet'; $s.WorkingDirectory='%ROOT%'; $s.Description='wechat-reader MCP service'; $s.Save()"
if exist "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\wechat-reader-service.lnk" (
  echo 已开启开机自启：登录 Windows 后服务自动后台运行。
  echo 取消自启：运行 autostart_off.bat
) else (
  echo 快捷方式创建失败，请手动以管理员权限重试。
)
pause
