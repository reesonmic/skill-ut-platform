#!/usr/bin/env bash
cd "$(dirname "$0")" || exit 1
python_bin=python3
if [[ -x .venv/bin/python ]]; then
    python_bin=.venv/bin/python
elif [[ -x venv/bin/python ]]; then
    python_bin=venv/bin/python
fi
export PYTHONIOENCODING=utf-8
echo "============================================"
echo "  Skill 单元测试平台 Web 工作台"
echo "  访问 http://127.0.0.1:8765"
echo "  Ctrl+C 停止服务"
echo "============================================"
exec "$python_bin" -m skillut serve --host 127.0.0.1 --port 8765
