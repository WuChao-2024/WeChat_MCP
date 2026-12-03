@echo off
rem 取消开机自启：删除 startup 里的服务快捷方式（不影响当前运行中的服务）
chcp 65001 >nul
set "LNK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\wechat-reader-service.lnk"
if exist "%LNK%" (
  del "%LNK%"
  echo 已取消开机自启。
) else (
  echo 本来就没开自启。
)
pause
