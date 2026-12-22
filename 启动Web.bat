@echo off
chcp 65001 >nul
cd /d %~dp0
echo ============================================
echo   Skill 单元测试平台 Web 工作台
echo   访问 http://127.0.0.1:8765
echo   关闭本窗口即停止服务
echo ============================================
python -m skillut serve --host 127.0.0.1 --port 8765
pause