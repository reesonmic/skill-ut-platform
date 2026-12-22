#!/usr/bin/env bash
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8
echo "============================================"
echo "  Skill 单元测试平台 Web 工作台"
echo "  访问 http://127.0.0.1:8765"
echo "  Ctrl+C 停止服务"
echo "============================================"
python3 -m skillut serve --host 127.0.0.1 --port 8765